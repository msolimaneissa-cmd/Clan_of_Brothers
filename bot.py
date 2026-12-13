# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════
#   bot.py — محرك بوت Clan of Brothers (النسخة الاحترافية)
#   البنية: config.py (الإعدادات) + SQLite (clan_brothers.db — WAL)
#   تخزن جداول SQLite الدائمة بيانات السيرفرات والأعضاء وXP والميزات،
#   بما فيها سجل إصدار MVP الدوري القابل للاستئناف.
# ════════════════════════════════════════════════════════════════

import asyncio
import functools
import hashlib
import io
import json
import logging
import sys
import threading
import urllib.parse
import math
import os
import random
import re
import time
from datetime import timedelta, datetime, timezone
from concurrent.futures import ThreadPoolExecutor

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

import config as C
import main as update_recovery
import streamer_audit
import runtime_health
import runtime_cache
import runtime_logging
import image_resources
from cogs.welcome_preview import WelcomePreview
from cogs.profile_leaderboard import ProfileLeaderboard, make_leaderboard_view
from cogs.tickets import Tickets, ticket_panel_embed
from cogs.shop import Shop, shop_panel_embed
from cogs.verification import Verification
from cogs.panels import Panels
from cogs.rooms import Rooms
from cogs.streamers import Streamers
from cogs.content import Content
from cogs.moderation import Moderation
from cogs.community import Community
from cogs.admin import Admin
from cogs.social import Social
from db import config_store, connection, member_history, mvp_transitions, profile_summary, schema, staff_roles, update_store
from db import daily as daily_claim
from db import xp as xp_store
from db import invite_cleanup, maintenance, mvp_runs, streamer_accounts, streamer_hub_sync, streamer_hubs, streamer_presence, streamer_registry
from db import streamers as streamer_store
from db import xp_actions

log = logging.getLogger(__name__)


# لا يُشغّل مُحدّث الملفات أو التنزيل التلقائي قبل اختبار التكامل والموافقة الصريحة (I1: قرار صريح — معطّل).
_AUTO_UPDATER_ENABLED = False
# إصلاح I4: أعلام التنظيف التلقائي باتت مفاتيح بيئة مقروءة (بدل ثوابت كود صارمة) مع
# الافتراضي 0 — تفعيلها يتطلب اختبار تكامل وتوثيق الاسترداد.
_AUTO_ROOM_CLEANUP_ENABLED = os.environ.get("AUTO_ROOM_CLEANUP_ENABLED", "").strip() == "1"
# Administrative room-ledger import requires separately approved staging first.
_GAME_ROOM_BACKFILL_ENABLED = os.environ.get("GAME_ROOM_BACKFILL_ENABLED", "").strip() == "1"
# The reservation-backed creation path requires reviewed migration and staging.
_GAME_ROOM_RESERVATIONS_ENABLED = C.GAME_ROOM_RESERVATIONS_ENABLED
# Legacy pending-offer retries cannot distinguish an uncertain successful send.
# إصلاح I2: المسار تحصّن شبكيًا (H29) لكنه يظل معطلًا افتراضيًا لحين مراجعة التسوية.
_LEGACY_FREE_GAME_PUBLISH_ENABLED = os.environ.get("LEGACY_FREE_GAME_PUBLISH_ENABLED", "").strip() == "1"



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
_migrate_mvp_period_schema = schema._migrate_mvp_period_schema
_db = connection.open_runtime(
    C.DB_FILE, C.PLATFORM_META, auto_migrate=C.AUTO_MIGRATIONS_ENABLED,
    bootstrap_phase_schema=C.PHASE_SCHEMA_BOOTSTRAP,
)

# أقفال التزامن ومنع التكرار + وقت بدء التشغيل للـ /health
_BOT_STARTED_AT: float = time.time()
_LOCKDOWN_LOCKS: dict[int, asyncio.Lock] = {}
_USER_CREATE_INFLIGHT: set[tuple[str, int, int]] = set()
_STREAMER_REVIEW_INFLIGHT: set[tuple[int, int]] = set()
_CLOSING_CHANNELS: set[int] = set()
TEMP_VOICE_COOLDOWN: dict[tuple[int, int], float] = {}
_BOOT_RECONCILED: set[int] = set()
_STAFF_AUTH_RECONCILED: set[int] = set()


def get_cfg(guild_id: int) -> dict:
    return config_store.get(_db, guild_id)


def save_cfg(guild_id: int, data: dict):
    config_store.save(_db, guild_id, data)


def cfg_update(guild_id: int, fn):
    """Mutate guild config inside the database's immediate write transaction."""
    return config_store.cfg_update(_db, guild_id, fn)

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


async def _fetch_guild_roles(guild):
    """Fetch the complete remote role list when a cache miss is consequential."""
    fetch_roles = getattr(guild, "fetch_roles", None)
    if not callable(fetch_roles):
        raise RuntimeError("Guild role cache miss cannot be verified without fetch_roles")
    return list(await fetch_roles())


def _role_from_list(roles, role_id=None, name=None):
    if role_id is not None:
        return next((role for role in roles if getattr(role, "id", None) == role_id), None)
    if not name:
        return None
    target = C.normalize_discord_name(name)
    return next((role for role in roles
                 if C.normalize_discord_name(getattr(role, "name", "")) == target), None)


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
    return staff_roles.records(_db, guild_id, C.STAFF_LEVELS)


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
    staff_roles.register(_db, guild_id, role_name, role_id, C.STAFF_LEVELS)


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
            except (connection.DatabaseError, ValueError) as ex:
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
    return math.isqrt(max(xp, 0) // C.LEVEL_XP_FACTOR)


def next_level_xp(lvl: int) -> int:
    return C.LEVEL_XP_FACTOR * (lvl + 1) ** 2


def member_level(guild_id: int, user_id: int) -> tuple[int, int]:
    """يرجع (المستوى الحالي، إجمالي الخبرة) للعضو في السيرفر."""
    xp = xp_store.read_balance(_db, guild_id, user_id)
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
        file = None
        try:
            file = discord.File(path, filename=os.path.basename(path))
            if embed:
                embed.set_image(url=f"attachment://{file.filename}")
            return await target.send(file=file, embed=embed, **kw)
        except Exception:
            pass
        finally:
            if file is not None:
                file.close()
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
        # [إصلاح البند 20] غياب قناة السجل لا يُضعف الإجراء بصمت — السطر
        # يُكتب في السجل الدوّار (.runtime/bot.log) كدليل دائم قابل للتدقيق.
        log.warning("[MOD-LOG-FALLBACK] قناة السجل %s غير متاحة — %s: %s",
                    channel_name, title, desc)
        return
    try:
        e = discord.Embed(title=title, description=desc, color=color,
                          timestamp=discord.utils.utcnow())
        await ch.send(embed=e)
    except Exception:
        # [إصلاح البند 20] فشل إرسال سجل الإدارة يُحفظ في السجل الدوّار بدل
        # الضياع الكامل (لا نعيد الإرسال — النتيجة قد تكون غير محسومة).
        log.exception("[MOD-LOG-FALLBACK] فشل إرسال سجل الإدارة — %s: %s", title, desc)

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






# ══════════════════════ الألواح التفاعلية (Persistent Views) ══════════════════════
async def reply_with_asset(interaction, embed, asset):
    """يرسل embed مع GIF محلي كـ reply إبدالي (assets/verify.gif وغيره) مع دعم defer المسبق."""
    p = asset_path(asset)
    sender = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    file = None
    try:
        if p:
            file = discord.File(p, os.path.basename(p))
            embed.set_image(url=f"attachment://{file.filename}")
            await sender(embed=embed, file=file, ephemeral=True)
        else:
            await sender(embed=embed, ephemeral=True)
    except Exception:
        try:
            sender = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
            await sender(embed=embed, ephemeral=True)
        except Exception:
            pass
    finally:
        if file is not None:
            file.close()


# ══════════════════════ حماية التفاعلات (قاعدة الثلاث ثواني) ══════════════════════
_STALE_REPLY_TASKS: set[asyncio.Task] = set()


async def _reply_stale_click(interaction):
    """محاولة رد ephemeral على ضغطة متأخرة (خلف المهلة) — فشلها متوقع ومسجّل فقط."""
    try:
        await interaction.response.send_message(
            "⏳ الضغطة وصلت متأخرة — اضغط الزر تاني، لسه شغال.", ephemeral=True)
    except Exception:
        log.debug("Stale interaction could not be answered (likely expired)")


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
        # إصلاح M12: رسالة للمستخدم بدل إسكات الضغطة — تُرسل من مهمة خلفية لأن
        # الفحص متزامن، والفشل متوقع لو التفاعل عدى لـ404 فيُسجَّل ولا يظهر للمستخدم.
        log.info("ضغطة متأخرة (%.1f ثانية) — تجاهلها بأمان", age)
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(_reply_stale_click(interaction))
            _STALE_REPLY_TASKS.add(task)
            task.add_done_callback(_STALE_REPLY_TASKS.discard)
        except RuntimeError:
            pass  # لا حلقة أحداث جارية (مسارات متزامنة/اختبارات) — لا رد ممكن أصلًا
        return True
    return False


class _SafeView(discord.ui.View):
    """أساس كل أزرار البوت — بيرفض الضغطات المتأخرة قبل ما توصل للكود نفسه."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _stale_click(interaction):
            return False
        return True

    async def on_error(self, interaction: discord.Interaction,
                       error: Exception, item: discord.ui.Item) -> None:
        # M-fix: أي استثناء في callback زرار يتسجل في اللوج بدل ما يضيع صامت،
        # ومحاولة واحدة للرد على العضو بدل "The application did not respond".
        log.exception("خطأ غير متوقع في زرار %s: %s", type(item).__name__, error)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "⚠️ حصل خطأ غير متوقع. جرّب تاني بعد شوية.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            else:
                await interaction.response.send_message(
                    "⚠️ حصل خطأ غير متوقع. جرّب تاني بعد شوية.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except Exception:  # noqa: BLE001 — الرد فشل كمان؛ اللوج هو المصدر
            pass


class _SafeModal(discord.ui.Modal):
    """نفس حماية الأزرار — لكن للنوافذ (الكابتشا، التقديمات، المتجر…)."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _stale_click(interaction):
            return False
        return True

    async def on_error(self, interaction: discord.Interaction,
                       error: Exception, item: discord.ui.Item) -> None:
        log.exception("خطأ غير متوقع في نافذة %s: %s", type(item).__name__, error)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "⚠️ حصل خطأ غير متوقع. جرّب تاني بعد شوية.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            else:
                await interaction.response.send_message(
                    "⚠️ حصل خطأ غير متوقع. جرّب تاني بعد شوية.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except Exception:  # noqa: BLE001 — الرد فشل كمان؛ اللوج هو المصدر
            pass


# Ticket components share the existing Safe bases and bot services without circular imports.
_tickets_subsystem = Tickets(globals(), _SafeView, _SafeModal)
TicketPrincessModal = _tickets_subsystem.components.TicketPrincessModal
_save_streamer_application = _tickets_subsystem.components._save_streamer_application
_cancel_pending_streamer_application = _tickets_subsystem.components._cancel_pending_streamer_application
TicketStreamerModal = _tickets_subsystem.components.TicketStreamerModal
TicketAppealModal = _tickets_subsystem.components.TicketAppealModal
TicketPanelView = _tickets_subsystem.components.TicketPanelView
TicketRatingView = _tickets_subsystem.components.TicketRatingView
_do_streamer_accept = _tickets_subsystem.components._do_streamer_accept
_do_streamer_reject = _tickets_subsystem.components._do_streamer_reject
_AcceptButton = _tickets_subsystem.components._AcceptButton
_RejectButton = _tickets_subsystem.components._RejectButton
TicketCloseView = _tickets_subsystem.components.TicketCloseView
StreamerTicketCloseView = _tickets_subsystem.components.StreamerTicketCloseView
_create_ticket = _tickets_subsystem.components._create_ticket


# Shop shares services and locks with Tickets and the rest of the bot.
_shop_subsystem = Shop(globals(), _SafeView, _SafeModal)
_shop_level_ok = _shop_subsystem.components._shop_level_ok
_shop_level_denied_embed = _shop_subsystem.components._shop_level_denied_embed
ShopCreateModal = _shop_subsystem.components.ShopCreateModal
ServiceActionsView = _shop_subsystem.components.ServiceActionsView
ShopPanelView = _shop_subsystem.components.ShopPanelView
VouchStarsView = _shop_subsystem.components.VouchStarsView
_update_vouch_footer = _shop_subsystem.components._update_vouch_footer
TicketDealModal = _shop_subsystem.components.TicketDealModal
_create_deal_ticket = _shop_subsystem.components._create_deal_ticket
ServiceDealModal = _shop_subsystem.components.ServiceDealModal
DealTicketView = _shop_subsystem.components.DealTicketView


# Verification shares the Safe bases and resolves bot services lazily.
_verification_subsystem = Verification(globals(), _SafeView, _SafeModal)
_CAPTCHA_ALPHABET = _verification_subsystem.components._CAPTCHA_ALPHABET
_CAPTCHA_STATES = _verification_subsystem.components._CAPTCHA_STATES
_CAPTCHA_LIFETIME = _verification_subsystem.components._CAPTCHA_LIFETIME
_CAPTCHA_COOLDOWN = _verification_subsystem.components._CAPTCHA_COOLDOWN
_CAPTCHA_LOCKOUT = _verification_subsystem.components._CAPTCHA_LOCKOUT
_captcha_state = _verification_subsystem.components._captcha_state
_captcha_issue = _verification_subsystem.components._captcha_issue
_captcha_expire = _verification_subsystem.components._captcha_expire
_captcha_check = _verification_subsystem.components._captcha_check
_render_captcha = _verification_subsystem.components._render_captcha
_captcha_send = _verification_subsystem.components._captcha_send
_captcha_timeout = _verification_subsystem.components._captcha_timeout
CaptchaModal = _verification_subsystem.components.CaptchaModal
AskCodeView = _verification_subsystem.components.AskCodeView
GateView = _verification_subsystem.components.GateView
_verified_slash_guard = _verification_subsystem.components._verified_slash_guard


# Panels resolve shared bot services lazily and preserve legacy integration aliases.
_panels_subsystem = Panels(globals(), _SafeView)
roles_panel_embeds = _panels_subsystem.components.roles_panel_embeds
_set_nation = _panels_subsystem.components._set_nation
_set_games = _panels_subsystem.components._set_games
ArabNationSelect = _panels_subsystem.components.ArabNationSelect
nation_role_name_safe = _panels_subsystem.components.nation_role_name_safe
ForeignNationSelect = _panels_subsystem.components.ForeignNationSelect
GamesSelect = _panels_subsystem.components.GamesSelect
StreamerFollowSelect = _panels_subsystem.components.StreamerFollowSelect
NationPanelView = _panels_subsystem.components.NationPanelView
GamesPanelView = _panels_subsystem.components.GamesPanelView
_toggle_alert_role = _panels_subsystem.components._toggle_alert_role
StreamerPanelView = _panels_subsystem.components.StreamerPanelView
upsert_panel = _panels_subsystem.components.upsert_panel
_upsert_panel_locked = _panels_subsystem.components._upsert_panel_locked
_get_static_panel_specs = _panels_subsystem.components._get_static_panel_specs
_sync_roles_panels = _panels_subsystem.components._sync_roles_panels
_sync_roles_panels_locked = _panels_subsystem.components._sync_roles_panels_locked
_panel_scan_channels = _panels_subsystem.components._panel_scan_channels
_panel_audit_signatures = _panels_subsystem.components._panel_audit_signatures
_audit_managed_messages = _panels_subsystem.components._audit_managed_messages
_panel_recovery_target = _panels_subsystem.components._panel_recovery_target
_panel_recovery_reference = _panels_subsystem.components._panel_recovery_reference
_panel_candidate_identity = _panels_subsystem.components._panel_candidate_identity
_scan_panel_candidates = _panels_subsystem.components._scan_panel_candidates
_panel_attempt_status = _panels_subsystem.components._panel_attempt_status
_approve_panel_candidate = _panels_subsystem.components._approve_panel_candidate
PanelRecoveryConfirmView = _panels_subsystem.components.PanelRecoveryConfirmView
_prepare_new_panel = _panels_subsystem.components._prepare_new_panel
_publish_new_panel = _panels_subsystem.components._publish_new_panel
PanelPublishConfirmView = _panels_subsystem.components.PanelPublishConfirmView


# Preserve public room integrations while resolving shared state lazily.
_rooms_subsystem = Rooms(globals(), _SafeView, _SafeModal)
temp_voice_cleanup = _rooms_subsystem.components.temp_voice_cleanup
_before_tvc = _rooms_subsystem.components._before_tvc
smart_room_cleanup = _rooms_subsystem.components.smart_room_cleanup
_before_smart_cleanup = _rooms_subsystem.components._before_smart_cleanup
game_room_cleanup = _rooms_subsystem.components.game_room_cleanup
_before_game_room_cleanup = _rooms_subsystem.components._before_game_room_cleanup
room_cleanup_status = _rooms_subsystem.components.room_cleanup_status
start_room_cleanup_tasks = _rooms_subsystem.components.start_room_cleanup_tasks
stop_room_cleanup_tasks = _rooms_subsystem.components.stop_room_cleanup_tasks
handle_temp_voice_join = _rooms_subsystem.components.handle_temp_voice_join
TempVoiceNameModal = _rooms_subsystem.components.TempVoiceNameModal
_tv_build_overwrites = _rooms_subsystem.components._tv_build_overwrites
_tv_sync_overwrites = _rooms_subsystem.components._tv_sync_overwrites
TempVoiceControlView = _rooms_subsystem.components.TempVoiceControlView
TempVoiceMoveView = _rooms_subsystem.components.TempVoiceMoveView
TempVoiceLimitView = _rooms_subsystem.components.TempVoiceLimitView
_sr_row = _rooms_subsystem.components._sr_row
_sr_by_chat = _rooms_subsystem.components._sr_by_chat
_sr_by_voice = _rooms_subsystem.components._sr_by_voice
_sr_save = _rooms_subsystem.components._sr_save
_sr_names = _rooms_subsystem.components._sr_names
_sr_title = _rooms_subsystem.components._sr_title
_sr_voices = _rooms_subsystem.components._sr_voices
_sr_in_voice = _rooms_subsystem.components._sr_in_voice
_sr_owner_overwrite = _rooms_subsystem.components._sr_owner_overwrite
_sr_color = _rooms_subsystem.components._sr_color
_sr_card_embed = _rooms_subsystem.components._sr_card_embed
_sr_panel_embed = _rooms_subsystem.components._sr_panel_embed
sr_panel_embed = _rooms_subsystem.components.sr_panel_embed
create_smart_room = _rooms_subsystem.components.create_smart_room
_create_smart_room_inner = _rooms_subsystem.components._create_smart_room_inner
_sr_announce_lfg = _rooms_subsystem.components._sr_announce_lfg
delete_smart_room = _rooms_subsystem.components.delete_smart_room
sr_update_card = _rooms_subsystem.components.sr_update_card
_sr_transfer = _rooms_subsystem.components._sr_transfer
_sr_wizard_embed = _rooms_subsystem.components._sr_wizard_embed
_sr_game_embed = _rooms_subsystem.components._sr_game_embed
SmartRoomCreateView = _rooms_subsystem.components.SmartRoomCreateView
SmartWizardView = _rooms_subsystem.components.SmartWizardView
SmartCardView = _rooms_subsystem.components.SmartCardView
SmartRoomDeleteConfirmView = _rooms_subsystem.components.SmartRoomDeleteConfirmView
SmartOwnerPanelView = _rooms_subsystem.components.SmartOwnerPanelView
SmartLimitSelectView = _rooms_subsystem.components.SmartLimitSelectView
SmartKickSelectView = _rooms_subsystem.components.SmartKickSelectView
SmartTransferSelectView = _rooms_subsystem.components.SmartTransferSelectView
SmartRenameModal = _rooms_subsystem.components.SmartRenameModal
smart_owner_left_guild = _rooms_subsystem.components.smart_owner_left_guild
smart_voice_track = _rooms_subsystem.components.smart_voice_track
_sr_sweep_empty = _rooms_subsystem.components._sr_sweep_empty
smart_reconcile = _rooms_subsystem.components.smart_reconcile
_gr_row = _rooms_subsystem.components._gr_row
_gr_save = _rooms_subsystem.components._gr_save
_gr_delete_db = _rooms_subsystem.components._gr_delete_db
_gr_save_preset = _rooms_subsystem.components._gr_save_preset
_gr_get_preset = _rooms_subsystem.components._gr_get_preset
_gr_mode_limit = _rooms_subsystem.components._gr_mode_limit
_gr_mode_meta = _rooms_subsystem.components._gr_mode_meta
_gr_channel_name = _rooms_subsystem.components._gr_channel_name
_gr_default_status = _rooms_subsystem.components._gr_default_status
_gr_can_rename = _rooms_subsystem.components._gr_can_rename
_gr_record_rename = _rooms_subsystem.components._gr_record_rename
_gr_match_game_name = _rooms_subsystem.components._gr_match_game_name
_gr_canonical_game = _rooms_subsystem.components._gr_canonical_game
_gr_find_active_game_room = _rooms_subsystem.components._gr_find_active_game_room
_room_backfill_visible = _rooms_subsystem.components._room_backfill_visible
_apply_room_backfill = _rooms_subsystem.components._apply_room_backfill
RoomBackfillConfirmView = _rooms_subsystem.components.RoomBackfillConfirmView
_room_recovery_admin = _rooms_subsystem.components._room_recovery_admin
_room_recovery_live_check = _rooms_subsystem.components._room_recovery_live_check
RoomRecoveryConfirmView = _rooms_subsystem.components.RoomRecoveryConfirmView
_gr_detect_member_game = _rooms_subsystem.components._gr_detect_member_game
_gr_majority_game = _rooms_subsystem.components._gr_majority_game
_gr_humans = _rooms_subsystem.components._gr_humans
_gr_build_overwrites = _rooms_subsystem.components._gr_build_overwrites
_gr_apply_status = _rooms_subsystem.components._gr_apply_status
game_hub_panel_embed = _rooms_subsystem.components.game_hub_panel_embed
_gr_panel_embed = _rooms_subsystem.components._gr_panel_embed
_gr_refresh_panel = _rooms_subsystem.components._gr_refresh_panel
_gr_refresh_lfg = _rooms_subsystem.components._gr_refresh_lfg
create_game_room = _rooms_subsystem.components.create_game_room
delete_game_room = _rooms_subsystem.components.delete_game_room
_gr_transfer_owner = _rooms_subsystem.components._gr_transfer_owner
handle_game_join_voice = _rooms_subsystem.components.handle_game_join_voice
game_voice_track = _rooms_subsystem.components.game_voice_track
_gr_identity_change_allowed = _rooms_subsystem.components._gr_identity_change_allowed
game_presence_track = _rooms_subsystem.components.game_presence_track
game_owner_left_guild = _rooms_subsystem.components.game_owner_left_guild
game_rooms_reconcile = _rooms_subsystem.components.game_rooms_reconcile
_gr_btn_cooldown = _rooms_subsystem.components._gr_btn_cooldown
GameHubPanelView = _rooms_subsystem.components.GameHubPanelView
GameCreateWizardView = _rooms_subsystem.components.GameCreateWizardView
GameKnockPickView = _rooms_subsystem.components.GameKnockPickView
GameKnockApproveView = _rooms_subsystem.components.GameKnockApproveView
GameRoomDeleteConfirmView = _rooms_subsystem.components.GameRoomDeleteConfirmView
GameRoomPanelView = _rooms_subsystem.components.GameRoomPanelView
GameModeSwitchView = _rooms_subsystem.components.GameModeSwitchView
GameRenameModal = _rooms_subsystem.components.GameRenameModal
GameStatusModal = _rooms_subsystem.components.GameStatusModal
GameStatusView = _rooms_subsystem.components.GameStatusView
GamePermitSelectView = _rooms_subsystem.components.GamePermitSelectView
GameBlockSelectView = _rooms_subsystem.components.GameBlockSelectView
GameTransferSelectView = _rooms_subsystem.components.GameTransferSelectView
GameActivitySelectView = _rooms_subsystem.components.GameActivitySelectView
admin_rooms_panel_embed = _rooms_subsystem.components.admin_rooms_panel_embed
_parse_color_input = _rooms_subsystem.components._parse_color_input
AdminCreateRoomModal = _rooms_subsystem.components.AdminCreateRoomModal
AdminRoomWizardView = _rooms_subsystem.components.AdminRoomWizardView
AdminEditMetaModal = _rooms_subsystem.components.AdminEditMetaModal
AdminPostContentModal = _rooms_subsystem.components.AdminPostContentModal
AdminEditRoomActionsView = _rooms_subsystem.components.AdminEditRoomActionsView
AdminEditChannelPickView = _rooms_subsystem.components.AdminEditChannelPickView
AdminDeleteConfirmView = _rooms_subsystem.components.AdminDeleteConfirmView
AdminDeleteChannelPickView = _rooms_subsystem.components.AdminDeleteChannelPickView
AdminRoomManagerView = _rooms_subsystem.components.AdminRoomManagerView


# Streamer and content integrations retain lazy compatibility aliases.
_streamers_subsystem = Streamers(globals(), _SafeView, _SafeModal)
_streamer_channel_id = _streamers_subsystem.components._streamer_channel_id
_streamer_platform_state = _streamers_subsystem.components._streamer_platform_state
_refresh_streamer_live_summary = _streamers_subsystem.components._refresh_streamer_live_summary
_publish_live_alert = _streamers_subsystem.components._publish_live_alert
_StreamerGoLiveSelect = _streamers_subsystem.components._StreamerGoLiveSelect
StreamerGoLiveView = _streamers_subsystem.components.StreamerGoLiveView
StreamerLiveModal = _streamers_subsystem.components.StreamerLiveModal
_fetch_text = _streamers_subsystem.components._fetch_text
parse_platforms = _streamers_subsystem.components.parse_platforms
_bare_platform = _streamers_subsystem.components._bare_platform
_yt_channel_id = _streamers_subsystem.components._yt_channel_id
_yt_feed_parse = _streamers_subsystem.components._yt_feed_parse
_yt_watch_live = _streamers_subsystem.components._yt_watch_live
_youtube_probe = _streamers_subsystem.components._youtube_probe
_twitch_parse = _streamers_subsystem.components._twitch_parse
_twitch_probe = _streamers_subsystem.components._twitch_probe
_kick_parse = _streamers_subsystem.components._kick_parse
_kick_probe = _streamers_subsystem.components._kick_probe
_tiktok_probe = _streamers_subsystem.components._tiktok_probe
_tiktok_scan = _streamers_subsystem.components._tiktok_scan
_fb_probe = _streamers_subsystem.components._fb_probe
_probe_platform = _streamers_subsystem.components._probe_platform
_stream_decide = _streamers_subsystem.components._stream_decide
_post_live = _streamers_subsystem.components._post_live
_post_off = _streamers_subsystem.components._post_off
_post_video = _streamers_subsystem.components._post_video
stream_watch_task = _streamers_subsystem.components.stream_watch_task
_before_stream_watch = _streamers_subsystem.components._before_stream_watch

_content_subsystem = Content(globals(), _SafeView, _SafeModal)
_gamerpower_link = _content_subsystem.components._gamerpower_link
_storefront_link = _content_subsystem.components._storefront_link
_storefront_name = _content_subsystem.components._storefront_name
_extract_storefront_link = _content_subsystem.components._extract_storefront_link
_resolve_gamerpower_store_url = _content_subsystem.components._resolve_gamerpower_store_url
_parse_gamerpower_date = _content_subsystem.components._parse_gamerpower_date
_normalize_gamerpower_offer = _content_subsystem.components._normalize_gamerpower_offer
_fetch_free_game_offers = _content_subsystem.components._fetch_free_game_offers
_free_game_embed = _content_subsystem.components._free_game_embed
_free_game_view = _content_subsystem.components._free_game_view
_find_posted_free_game = _content_subsystem.components._find_posted_free_game
_process_free_game_offers = _content_subsystem.components._process_free_game_offers
free_games_task = _content_subsystem.components.free_games_task
_wait_free_games_task = _content_subsystem.components._wait_free_games_task


# Moderation services resolve shared bot state lazily.
_moderation_subsystem = Moderation(globals(), _SafeView)
_touch_lockdown = _moderation_subsystem.components._touch_lockdown
_is_exempt = _moderation_subsystem.components._is_exempt
_strip_zw = _moderation_subsystem.components._strip_zw
_ar_norm = _moderation_subsystem.components._ar_norm
_en_pattern = _moderation_subsystem.components._en_pattern
profanity_hit = _moderation_subsystem.components.profanity_hit
profanity_penalty = _moderation_subsystem.components.profanity_penalty
_record_profanity_strike = _moderation_subsystem.components._record_profanity_strike
handle_profanity = _moderation_subsystem.components.handle_profanity
handle_trap = _moderation_subsystem.components.handle_trap
TrapAlertView = _moderation_subsystem.components.TrapAlertView
handle_everyone_here_guard = _moderation_subsystem.components.handle_everyone_here_guard
handle_spam = _moderation_subsystem.components.handle_spam
handle_join_raid = _moderation_subsystem.components.handle_join_raid
_has_blocked_link = _moderation_subsystem.components._has_blocked_link
handle_links = _moderation_subsystem.components.handle_links
handle_audit_entry = _moderation_subsystem.components.handle_audit_entry
start_lockdown = _moderation_subsystem.components.start_lockdown
_start_lockdown_inner = _moderation_subsystem.components._start_lockdown_inner
end_lockdown = _moderation_subsystem.components.end_lockdown
_end_lockdown_inner = _moderation_subsystem.components._end_lockdown_inner
LockdownEndView = _moderation_subsystem.components.LockdownEndView
lockdown_watchdog = _moderation_subsystem.components.lockdown_watchdog
_before_watchdog = _moderation_subsystem.components._before_watchdog
run_fixperms = _moderation_subsystem.components.run_fixperms


# Community components resolve shared bot services lazily.
_community_subsystem = Community(globals(), _SafeView)
suggest_card_embed = _community_subsystem.components.suggest_card_embed
WelcomeGreetView = _community_subsystem.components.WelcomeGreetView
SuggestionView = _community_subsystem.components.SuggestionView
_render_welcome_card_sync = _community_subsystem.components._render_welcome_card_sync
make_welcome_card = _community_subsystem.components.make_welcome_card
_render_invite_card_sync = _community_subsystem.components._render_invite_card_sync
make_invite_card = _community_subsystem.components.make_invite_card
_welcome_static_panel_embed = _community_subsystem.components._welcome_static_panel_embed
send_rank_help_ephemeral = _community_subsystem.components.send_rank_help_ephemeral
MemberQuickGuideView = _community_subsystem.components.MemberQuickGuideView
LevelUpQuickView = _community_subsystem.components.LevelUpQuickView
_commands_guide_embed = _community_subsystem.components._commands_guide_embed
_staff_security_matrix_embed = _community_subsystem.components._staff_security_matrix_embed
StaffOpsGuideView = _community_subsystem.components.StaffOpsGuideView
_staff_ops_guide_embed = _community_subsystem.components._staff_ops_guide_embed
_levelup_guide_embed = _community_subsystem.components._levelup_guide_embed
_is_allowed_media_url = _community_subsystem.components._is_allowed_media_url
handle_suggestions = _community_subsystem.components.handle_suggestions
_invite_btn_cd = _community_subsystem.components._invite_btn_cd
_invite_tier_for_member = _community_subsystem.components._invite_tier_for_member
_get_personal_invite_row = _community_subsystem.components._get_personal_invite_row
_invite_target_channel = _community_subsystem.components._invite_target_channel
_ensure_personal_invite = _community_subsystem.components._ensure_personal_invite
_create_timed_personal_invite = _community_subsystem.components._create_timed_personal_invite
_invite_share_text = _community_subsystem.components._invite_share_text
_invite_card_embed = _community_subsystem.components._invite_card_embed
_sync_personal_invite_tier = _community_subsystem.components._sync_personal_invite_tier
invite_hub_panel_embed = _community_subsystem.components.invite_hub_panel_embed
_InviteDurationSelect = _community_subsystem.components._InviteDurationSelect
InviteShareToolsView = _community_subsystem.components.InviteShareToolsView
_send_private_invite_card = _community_subsystem.components._send_private_invite_card
InviteHubView = _community_subsystem.components.InviteHubView
_refresh_invites = _community_subsystem.components._refresh_invites
_track_invite = _community_subsystem.components._track_invite
_recent_invite_attributions = _community_subsystem.components._recent_invite_attributions


# Administrative callbacks resolve shared bot services lazily.
_admin_subsystem = Admin(globals(), _SafeView, _SafeModal)
preview_server_structure = _admin_subsystem.components.preview_server_structure
preview_gateway_permissions = _admin_subsystem.components.preview_gateway_permissions
preview_upgrade_overview = _admin_subsystem.components.preview_upgrade_overview
WipeConfirmView = _admin_subsystem.components.WipeConfirmView
WipeNameModal = _admin_subsystem.components.WipeNameModal


_WELCOME_GREET_XP = 10
_WELCOME_GREET_DAILY_CAP = 5






# ── منطق اختيار الجنسيات والألعاب ──




# ── اختيار الجنسيات (ثنائي اللغة كامل AR + EN عشان الأجانب يفهموا فورًا) ──


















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
















def _is_registered_streamer(guild_id: int, user_id: int) -> bool:
    return streamer_store.is_registered(_db, guild_id, user_id)


def _resolve_channel_streamer_owner(guild_id: int, channel_id: int) -> int | None:
    """يرجع صاحب قناة المنصة النشطة، مع دعم مراجع القنوات القديمة أثناء الترحيل."""
    return streamer_store.channel_owner(_db, guild_id, channel_id)


def _build_streamer_status_embed(guild: discord.Guild, target_uid: int,
                                 fallback_user: discord.abc.User | None = None) -> discord.Embed | None:
    """يبني لوحة خاصة تعرض حسابات الصانع وقنوات كل منصة وحالة البث المستقلة."""
    row = streamer_store.dashboard_record(_db, guild.id, target_uid)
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

    merged = await asyncio.to_thread(streamer_accounts.merge_platforms, C.DB_FILE, gid, target_uid, found)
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
    channel_rows = await asyncio.to_thread(streamer_accounts.active_channels, C.DB_FILE, gid, target_uid)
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
    result = streamer_accounts.disconnect(C.DB_FILE, guild_id, user_id, platform, tuple(C.PLATFORM_META))
    return _finish_disconnect_streamer_platform(guild_id, user_id, platform, result)


def _finish_disconnect_streamer_platform(guild_id: int, user_id: int, platform: str, result) -> str:
    status, old_handle, selected = result
    if status == "missing":
        return "❌ لا يوجد حساب بث مرتبط بهذا العضو."
    if status == "empty":
        return "ℹ️ لا توجد منصات مرتبطة حاليًا."
    if status == "not_linked":
        return "ℹ️ هذه المنصة غير مرتبطة بحسابك."
    for key in selected:
        STREAM_DUE.pop((guild_id, user_id, key), None)
        STREAM_FAILS.pop((guild_id, user_id, key), None)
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
        platform = self.values[0]
        outcome = await asyncio.to_thread(streamer_accounts.disconnect, C.DB_FILE,
                                          interaction.guild_id, self.owner_id, platform, tuple(C.PLATFORM_META))
        result = _finish_disconnect_streamer_platform(interaction.guild_id, self.owner_id, platform, outcome)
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
        row = await asyncio.to_thread(streamer_registry.platform_row, C.DB_FILE, interaction.guild_id, self.owner_id)
        connected = json.loads(row[0] or "{}") if row and row[0] else {}
        if not connected.get(platform):
            return await interaction.response.send_message(
                "⚠️ هذه المنصة لم تعد مرتبطة بحسابك.", ephemeral=True
            )
        emoji, name = C.PLATFORM_META.get(platform, ("🔴", "YouTube"))
        theme_row = await asyncio.to_thread(streamer_registry.theme_row, C.DB_FILE, interaction.guild_id, self.owner_id)
        theme_key = theme_row[0] if theme_row and theme_row[0] in C.STREAMER_THEMES else "platform"
        theme = C.STREAMER_THEMES[theme_key]
        theme_color = theme["color"] or C.PLATFORM_COLORS.get(platform, 0xFF0000)
        await interaction.response.defer(ephemeral=True, thinking=True)
        card = None
        file = None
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
            file = discord.File(card, filename="live_preview.png")
            await interaction.followup.send(
                embed=embed, file=file,
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as ex:
            log.warning("تعذّرت معاينة بطاقة البث للعضو %s: %s", self.owner_id, ex)
            await interaction.followup.send(
                "⚠️ تعذّر تجهيز المعاينة الآن.", ephemeral=True
            )
        finally:
            if file is not None:
                file.close()
            if card is not None:
                card.close()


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
        await interaction.response.defer()
        changed = await asyncio.to_thread(streamer_registry.set_theme, C.DB_FILE,
                                          interaction.guild_id, self.owner_id, theme_key)
        if not changed:
            return await interaction.edit_original_response(content="⚠️ الحساب لم يعد متاحًا | Account unavailable.",
                                                            embed=None, view=None,
                                                            allowed_mentions=discord.AllowedMentions.none())
        theme = C.STREAMER_THEMES[theme_key]
        embed = discord.Embed(
            title="🎨 تم حفظ قالب قناتك",
            description=(
                f"**القالب الحالي:** {theme['label']}\n"
                "سيُستخدم في بطاقات البث والتنبيهات القادمة. يمكنك تغييره من اللوحة في أي وقت."
            ),
            color=theme["color"] or 0x5865F2,
        )
        await interaction.edit_original_response(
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
        row = await asyncio.to_thread(streamer_registry.platform_row, C.DB_FILE, interaction.guild_id, owner_uid)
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
        row = await asyncio.to_thread(streamer_registry.platform_row, C.DB_FILE, interaction.guild_id, owner_uid)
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
        row = await asyncio.to_thread(streamer_registry.platform_row, C.DB_FILE, interaction.guild_id, owner_uid)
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
        row = await asyncio.to_thread(streamer_registry.platform_row, C.DB_FILE, interaction.guild_id, owner_uid)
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
        row = await asyncio.to_thread(streamer_registry.theme_row, C.DB_FILE, interaction.guild_id, owner_uid)
        current = row[0] if row and row[0] in C.STREAMER_THEMES else "platform"
        await interaction.response.send_message(
            "اختر قالب ألوان التنبيهات والبطاقات.",
            view=StreamerThemeView(owner_uid, current),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )




# ── المتجر (حماية مزدوجة: لفل 5+ + تذكرة صفقة) ──


# ── الاقتراحات: كارت تصويت + أزرار الإدارة ──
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

    def _persistent_view_registrars(self):
        """Single manifest consumed by startup and offline registration-parity tests."""
        return (
            _verification_subsystem.register_persistent_views,
            _community_subsystem.register_welcome_view,
            _panels_subsystem.register_persistent_views,
            _tickets_subsystem.register_persistent_views,
            _shop_subsystem.register_persistent_views,
            _community_subsystem.register_suggestion_view,
            _moderation_subsystem.register_persistent_views,
            _rooms_subsystem.register_persistent_views,
            _community_subsystem.register_guide_views,
            F.register_persistent_views,
        )

    async def setup_hook(self):
        if F.bot is not self:
            raise RuntimeError("Social subsystem belongs to a different bot")
        await self.add_cog(WelcomePreview(staff_level=staff_level, make_card=make_welcome_card,
                                          view_factory=WelcomeGreetView, server_name=C.SERVER_NAME))
        await self.add_cog(_profile_subsystem)
        await self.add_cog(_tickets_subsystem)
        await self.add_cog(_shop_subsystem)
        await self.add_cog(_verification_subsystem)
        await self.add_cog(_panels_subsystem)
        await self.add_cog(_rooms_subsystem)
        await self.add_cog(_streamers_subsystem)
        await self.add_cog(_content_subsystem)
        await self.add_cog(_moderation_subsystem)
        await self.add_cog(_community_subsystem)
        await self.add_cog(_admin_subsystem)
        await self.add_cog(F)
        # 🔒 حارس التحقق العام على جميع أوامر السلاش:
        # يمنع أي غريب (غير موثّق) من استخدام أوامر السيرفر (/gameroom /daily /invites /gift...) قبل التفعيل!


        self.tree.interaction_check = _verification_subsystem.components._verified_slash_guard

        # تسجيل جميع الألواح الثابتة (Persistent Views)
        for register_view in self._persistent_view_registrars():
            register_view(self)
        # أوامر سلاش (منع التكرار نهائيًا بين النسخة العالمية ونسخة السيرفر)
        if C.GUILD_ID:
            gobj = discord.Object(id=C.GUILD_ID)
            self.tree.copy_global_to(guild=gobj)
            await self.tree.sync(guild=gobj)
            # إصلاح M29 — سياسة معلنة صراحةً: البوت مُقَيد بسيرفر واحد (GUILD_ID + STRICT_GUILD_LOCK)،
            # فالأوامر العالمية تُمسح في كل إقلاع لمنع التكرار. لو احتاج التطبيق العمل في أكثر
            # من سيرفر مستقبلًا: شيل الشرط ده وفعّل المسار العالمي أدناه بدل المسح.
            if self.application_id:
                try:
                    await self.http.bulk_upsert_global_commands(self.application_id, [])
                except Exception as ex:
                    log.warning("تعذّر تنظيف الأوامر العالمية المكررة: %s", ex)
            log.info("الأوامر اتسّنت للسيرفر %s فورًا (بدون تكرار)", C.GUILD_ID)
        else:
            await self.tree.sync()
            log.info("الأوامر اتسّنت عالميًا (من دقيقة لساعة)")
        # مهام الخلفية
        lockdown_watchdog.start()
        if _AUTO_ROOM_CLEANUP_ENABLED:
            temp_voice_cleanup.start()
            smart_room_cleanup.start()
            game_room_cleanup.start()
        voice_xp_task.start()
        if C.PURGE_EXPIRED_ENABLED:
            purge_expired_task.start()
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
        # إصلاح L34: إيقاف مرتّب للمهام الدورية قبل checkpoint وإغلاق الاتصال —
        # كي لا تستخدم مهمة جارية اتصالًا مقفل أثناء الإيقاف.
        for _task in (voice_xp_task, auto_update_task, stats_task, auto_slow_task,
                      purge_expired_task, mvp_spotlight_task,
                      memory_janitor_task, presence_rotator_task,
                      lockdown_watchdog, temp_voice_cleanup, smart_room_cleanup,
                      game_room_cleanup, stream_watch_task, free_games_task):
            try:
                _task.stop()
            except Exception:
                pass
        try:
            connection.checkpoint_and_close(_db)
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






# ══════════════════════ فلتر الشتائم — أي إساءة = كتم متدرج ══════════════════════
_ZW_RX = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad]")






_AR_SUB = [re.sub(r"[\s._*\-]+", "", w) for w in
           (_ar_norm(w) for w in C.PROFANITY_AR_SUB) if w]
_AR_WORD = {_ar_norm(w) for w in C.PROFANITY_AR_WORD}


_EN_RX = [_en_pattern(w) for w in C.PROFANITY_EN]
_CYR_SUB = [w.lower() for w in getattr(C, "PROFANITY_CYRILLIC", []) if w]










# ── الطبقة 1: المصيدة الأمنية 🚨・dont-type ──




# ── الطبقة 2: صائد السبام + وضع الطوارئ التلقائي ──
_EVERYONE_HERE_RX = re.compile(r"(?:^|\s|[^\w])@(everyone|here)(?:\b|$)", re.I)






# ── الطبقة 3: صد موجات الدخول الوهمية (متوازن: مفيش بريء يتحظر) ──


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




# ── وضع الطوارئ (Auto-Lockdown) + المراقب الزمني ──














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
    # الجنسيات؛ الرتب القديمة الخاصة بالألعاب لا تُنشأ أو تُعدّل هنا.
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
    except (connection.DatabaseError, ValueError) as ex:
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
    """🚨 صلاحيات المصيدة الأمنية: ظاهرة للجميع للقراءة فقط (تحذير بصري دائم)،
    والكتابة للموثّقين فقط — أي عضو موثّق يكتب فيها يُصطاد تلقائيًا (كتم 7 أيام).
    الغريب قبل التفعيل يراها ولا يستطيع الكتابة فيها إطلاقًا."""
    ows = {
        guild.default_role: ov(
            view_channel=True,
            send_messages=False,
            read_message_history=True,
            send_messages_in_threads=False,
            create_public_threads=False,
            add_reactions=False,
            attach_files=False,
            embed_links=False,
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
        C.CAT_COMMUNITY: {**verified_ows(guild), **sows},
        C.CAT_GAMING: {**verified_ows(guild), **sows},
        C.CAT_SHOP: {**verified_ows(guild, send=False), **psows},
        C.CAT_OPS: {guild.default_role: ov(view_channel=False), **sows},
        C.CAT_AFK: {**verified_ows(guild), **sows},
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
    """يحمي القنوات المرتبطة بصانع محتوى من snapshot SQLite قصير مستقل."""
    return streamer_hub_sync.track_ids(C.DB_FILE, guild_id)


# مسارات حذف القنوات القديمة لا تعمل افتراضيًا، حتى لو بدأ /setup أو التوفيق التلقائي.
_LEGACY_CHANNEL_CLEANUP_ENABLED = C.LEGACY_CHANNEL_CLEANUP_ENABLED


async def _delete_legacy_stream_platform_channels(
    guild: discord.Guild,
    errors: list[str],
) -> int:
    """Delete disabled-by-default legacy channels behind durable CAS intents."""
    legacy_aliases = _legacy_stream_platform_channel_aliases()
    if not _LEGACY_CHANNEL_CLEANUP_ENABLED:
        if any(C.normalize_discord_name(channel.name) in legacy_aliases
               for channel in getattr(guild, "text_channels", ())):
            errors.append("حذف قنوات المنصات القديمة معطّل؛ أُبقيت القنوات | Legacy channel cleanup disabled")
        return 0
    try:
        protected_ids = await asyncio.to_thread(_tracked_streamer_channel_ids, guild.id)
    except Exception as ex:
        errors.append(f"تعذّرت قراءة مراجع القنوات؛ لم يُحذف شيء: {ex}")
        return 0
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
            snapshot = await asyncio.to_thread(
                streamer_hub_sync.channel_snapshot, C.DB_FILE, guild.id, channel.id,
            )
            if snapshot != ((), ()):
                continue
            token = await asyncio.to_thread(
                streamer_hub_sync.reserve, C.DB_FILE, guild.id, 0,
                "legacy_channel_delete", snapshot, (f"channel:{channel.id}",),
                snapshot_kind="channel", resource_id=channel.id,
            )
        except streamer_hub_sync.Conflict as ex:
            errors.append(f"{channel.name}: تغيّرت المراجع؛ لم يُحذف | {ex}")
            continue
        except Exception as ex:
            errors.append(f"{channel.name}: تعذّر إنشاء حجز آمن؛ لم يُحذف شيء: {ex}")
            continue
        try:
            await channel.delete(
                reason="إزالة قنوات المنصات العامة المتقاعدة؛ التنبيهات أصبحت بقنوات كل صانع",
            )
        except Exception as ex:
            try:
                await asyncio.to_thread(
                    streamer_hub_sync.mark_unknown, C.DB_FILE, guild.id, token,
                    f"Discord delete response uncertain: {ex}",
                )
            except Exception:
                log.exception("Legacy channel delete remains reserved after an uncertain response")
            errors.append(
                f"تعذّر تأكيد حذف القناة العامة القديمة {channel.name}؛ أوقفنا الإعادة للمراجعة: {ex}"
            )
            continue

        removed += 1
        F._STICKY_MSG_IDS.pop(channel.id, None)
        F._STICKY_COUNTERS.pop(channel.id, None)
        task = F._STICKY_TASKS.pop(channel.id, None)
        if task is not None and not task.done():
            task.cancel()
        try:
            finished = await asyncio.to_thread(
                streamer_hub_sync.finish_legacy_delete, C.DB_FILE, guild.id,
                channel.id, token, snapshot,
            )
        except streamer_hub_sync.OutcomeUnknown as ex:
            errors.append(f"حُذفت {channel.name} لكن حفظ النتيجة غير مؤكد؛ راجعها قبل أي محاولة: {ex}")
            continue
        except Exception as ex:
            errors.append(f"حُذفت {channel.name} لكن تعذّر تأكيد حالة SQLite؛ مراجعة يدوية مطلوبة: {ex}")
            continue
        if not finished:
            errors.append(f"حُذفت {channel.name} لكن تغيّر snapshot؛ راجع Discord وقاعدة البيانات قبل الإعادة")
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
    try:
        await asyncio.to_thread(streamer_hub_sync.clear_sticky, C.DB_FILE, channel.id)
    except Exception as ex:
        errors.append(f"{channel.name}: تأكيد حذف sticky_state غير مؤكد بعد الأرشفة: {ex}")
        return False
    return True


# لا يُفعّل تنظيف رسائل البوت القديمة تلقائيًا قبل تجربة معتمدة ومراجعة مستقلة.
_LEGACY_MESSAGE_CLEANUP_ENABLED = os.environ.get("LEGACY_MESSAGE_CLEANUP_ENABLED", "").strip() == "1"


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
        runtime_cache.bounded_store(_ASSET_SHA_CACHE, path, (mt, digest), max_entries=128)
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




async def _publish_panel(guild, channel, key, sender):
    """إصلاح setup يحدّث المسجل فقط؛ النشر الجديد يحتاج مسارًا منفصلًا."""
    return await upsert_panel(guild, channel, key, sender, allow_create=False)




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
            file = _make_file()
            try:
                return await channel.send(content=content, embed=embed, view=view,
                                          file=file, allowed_mentions=discord.AllowedMentions.none())
            finally:
                if file is not None:
                    file.close()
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
                    except Exception as ex:  # إصلاح M9: سجّل الفشل بدل إبلعه صمتًا
                        errors.append(f"🔒 رتبة الإدارة {r.name}: {ex}")
            continue
        keys = C.LEVEL_ROLE_PERMS.get(r.name) or level_perms_norm.get(norm_r)
        if keys is None:
            # إصلاح C7: التصفير الصفري يقتصر على رتب البوت المعروفة (سلّم المستويات) فقط —
            # أي رتبة مخصصة غير معروفة تُترك كما هي؛ التعديل الأعمى كان يمسح رتب بوتات
            # أخرى وتخصيصات المالك ولا يعرف عنها شيئًا.
            continue
        want = discord.Permissions(**{k: True for k in keys})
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
                await r.edit(**edits, reason="harden: level ladder / anti-mass-ping")
        except Exception as ex:  # إصلاح M9: سجّل الفشل بدل إبلعه صمتًا
            errors.append(f"🔒 رتبة {r.name}: {ex}")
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


async def final_structure_audit(guild: discord.Guild, cats: dict, errors: list) -> dict:
    """🔍 التدقيق النهائي في آخر /setup — «مفيش أخطاء صامتة»:
    1) التحقق من مطابقة كل قنوات الخطة المعتمدة (26 قناة) لمواضعها في CATEGORY_CHANNEL_PLAN.
    2) إعادة فرض صلاحيات الأقسام والقنوات المتخصصة بنفس منطق /fixperms (تصحيح فوري لأي انحراف).
    3) التحقق من ربط روم AFK بإعدادات السيرفر.
    يرجع تقرير (misplaced/fixed) ويضيف أي فشل إلى errors — لا شيء يتخطى بصمت."""
    audit = {"misplaced": [], "fixed": 0, "errors": 0}
    audit_errors: list = []
    # 1) فحص المواضع ضد الخطة المعتمدة
    for cat_name, planned_names in C.CATEGORY_CHANNEL_PLAN.items():
        cat = cats.get(cat_name) or find_category(guild, cat_name)
        if cat is None:
            audit_errors.append(f"تدقيق: القسم {cat_name} غير موجود")
            continue
        for name in planned_names:
            if name in C.PLAN_VOICE_CHANNELS:
                ch = find_voice_channel(guild, name)
            else:
                ch = find_text_channel(guild, name)
            if ch is None:
                audit_errors.append(f"تدقيق: القناة {name} غير موجودة")
            elif getattr(ch, "category_id", None) != cat.id:
                audit["misplaced"].append(name)
    # 2) إعادة فرض الصلاحيات القياسية (تصحيح تلقائي لأي انحراف اكتشفناه أو لم نكتشفه)
    try:
        fixed, fp_errors = await run_fixperms(guild)
        audit["fixed"] = fixed
        audit_errors.extend(fp_errors)
    except Exception as ex:
        audit_errors.append(f"تدقيق fixperms: {ex}")
    # 3) ربط AFK
    afk_ch = find_voice_channel(guild, C.CH_AFK)
    if afk_ch is None:
        audit_errors.append(f"تدقيق: روم {C.CH_AFK} غير موجودة")
    elif guild.afk_channel is None or guild.afk_channel.id != afk_ch.id:
        try:
            await guild.edit(afk_channel=afk_ch, afk_timeout=900,
                             reason="final-audit — ربط AFK")
            audit["fixed"] += 1
        except Exception as ex:
            audit_errors.append(f"تدقيق ربط AFK: {ex}")
    if audit["misplaced"]:
        audit_errors.append(
            "تدقيق: قنوات خارج مواضع الخطة — " + "، ".join(audit["misplaced"]))
    errors.extend(audit_errors)
    audit["errors"] = len(audit_errors)
    return audit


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
    for old_voice_name, canonical_name in C.LEGACY_VOICE_RENAMES.items():
        if find_voice_channel(guild, canonical_name) is not None:
            continue
        old_voice = find_voice_channel(guild, old_voice_name)
        if old_voice is not None:
            try:
                await old_voice.edit(name=canonical_name, reason="/setup — ترقية اسم فويس قديم")
            except Exception as ex:
                errors.append(f"فويس قديم {old_voice_name}: {ex}")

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
    # 🔒 الغريب قبل التفعيل يرى القوانين + التفعيل + المصيدة (كلها قراءة فقط) — الترحيب والرتب مخفيان حتى يتفعّل،
    # وقناة التفعيل تختفي بعد التوثيق، والمصيدة تظل مفتوحة الكتابة للموثّقين فقط لاصطياد الحسابات المخترقة.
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

    # ── 6) General: كل القنوات العامة للأعضاء (الخطة المعتمدة — 7 قنوات) ──
    # الشات العام + الأوامر + الدعوات + التعريف + الميديا المدمجة + الاقتراحات + عدّاد الأعضاء
    gen = cats[C.CAT_GENERAL]
    ch_chat = await ensure_text(guild, gen, C.CH_CHAT, errors)
    ch_cmds = await ensure_text(guild, gen, C.CH_COMMANDS, errors)
    ch_inv = await ensure_text(guild, gen, C.CH_INVITES, errors,
                               overwrites={**verified_ows(guild, send=False), **psows})
    ch_intro = await ensure_text(guild, gen, C.CH_INTRO, errors)
    ch_media = await ensure_text(guild, gen, C.CH_MEDIA, errors, overwrites=media_ows(guild))
    ch_sugg = await ensure_text(guild, gen, C.CH_SUGGESTIONS, errors)

    # ── 7) Community: مدخلا إنشاء الروومات فقط — كل الروومات الديناميكية تتولد هنا ──
    community = cats[C.CAT_COMMUNITY]
    game_play_ch = await ensure_text(
        guild, community, C.CH_GAME_PLAY, errors,
        overwrites={**verified_ows(guild, send=False), **psows})
    # لوحة الروومات الترفيهية (hangout-rooms): تُنشأ دائمًا — النسخة القديمة room-panel-legacy
    # تُرقّى باسمها عبر LEGACY_CHANNEL_RENAMES قبل الوصول هنا
    hangout_ch = await ensure_text(guild, community, C.CH_SMART_ROOM, errors,
                                   overwrites={**verified_ows(guild, send=False), **psows})

    # ── 8) عدّاد الأعضاء في General + روم AFK في قسمها السفلي الخاص 🔇 ──
    stats_v = None
    try:
        for v in guild.voice_channels:
            if v.name.startswith("👥・الأعضاء") or v.name == C.CH_STATS:
                stats_v = v
                break
        stats_ows = {**verified_ows(guild, send=False, connect=False), **psows}
        if stats_v is None:
            stats_v = await guild.create_voice_channel(
                C.CH_STATS, category=gen,
                overwrites=stats_ows,
                reason="/setup — stats channel")
        else:
            await stats_v.edit(
                category=gen,
                overwrites=stats_ows,
                reason="/setup — stats overwrites")
        if stats_v:
            await asyncio.to_thread(cfg_update, guild.id, lambda d: d.__setitem__("stats_channel_id",
                                                         stats_v.id))
    except Exception:
        pass
    afk_v = await ensure_voice(guild, cats[C.CAT_AFK], C.CH_AFK, errors, afk_voice_ows(guild))
    try:
        if afk_v and guild.afk_channel != afk_v:
            await guild.edit(afk_channel=afk_v, afk_timeout=900,
                             reason="/setup — ربط AFK (15 دقيقة)")
    except Exception as e:
        errors.append(f"ربط AFK: {e}")
    await _order_channels([ch_chat, ch_cmds, ch_inv, ch_intro, ch_media, ch_sugg, stats_v])
    await _order_channels([game_play_ch, hangout_ch])
    if game_play_ch is not None:
        try:
            await _publish_panel(
                guild, game_play_ch, "game_hub",
                await _panel_sender(game_play_ch, game_hub_panel_embed(),
                                    GameHubPanelView(), image_name="gaming", panel_key="game_hub"))
        except Exception as e:
            errors.append(f"لوحة روومات الألعاب: {e}")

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
    deleted_stream_channels = await _delete_legacy_stream_platform_channels(
        guild, errors,
    )
    await _order_channels([op_chat, admin_rooms_ch, op_plog, op_slog])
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
        # إصلاح إنتاجي: create_automod_rule يتوقّع كائنات Snowflake (رتب) وليس أرقامًا —
        # مررنا ints فكان يفشل بـ 'int' object has no attribute 'id' في كل /setup.
        staff_role_objs = [role for _name, _level, role in _trusted_staff_roles(guild)]
        upper_staff_role_objs = [
            role for _name, level, role in _trusted_staff_roles(guild, min_level=4)
        ]
        # لا رتب موثوقة مسجّلة بعد (قاعدة جديدة) → لا إعفاءات إطلاقًا؛ الأدمن يستثني نفسه
        # تلقائيًا لأن قواعد AutoMod لا تنطبق على من يملك manage_guild.
        staff_role_objs = [r for r in staff_role_objs if getattr(r, "id", None)]
        upper_staff_role_objs = [r for r in upper_staff_role_objs if getattr(r, "id", None)]
        if "🛡️・منشن فيضاني | Mention flood" not in existing_rules:
            await guild.create_automod_rule(
                name="🛡️・منشن فيضاني | Mention flood",
                event_type=discord.AutoModRuleEventType.message_send,
                trigger=discord.AutoModTrigger(
                    type=discord.AutoModRuleTriggerType.mention_spam,
                    mention_limit=C.SPAM_MENTION_MAX_ALLOWED),
                actions=[discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.block_message)],
                exempt_roles=staff_role_objs, enabled=True,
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
                exempt_roles=upper_staff_role_objs, enabled=True,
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
                exempt_roles=staff_role_objs, enabled=True,
                reason="/setup — AutoMod scam & external invite backstop")
    except Exception as ex:
        errors.append(f"AutoMod: {ex}")

    # ── 11) Gaming: قنوات نصية ثابتة فقط (شات + أخبار + ألعاب مجانية) ──
    # مدخل إنشاء الروومات (game-rooms) في Community — الروومات الديناميكية تتولد هناك
    game_categories = []
    gcat = cats[C.CAT_GAMING]
    if C.GAME_SECTIONS_SEPARATE:
        # Each game can also have its own chat and clips category; the shared
        # LFG destination remains the central gaming chat.
        g_chat = await ensure_text(guild, gcat, C.GAM_CHAT, errors)
        g_news = await ensure_text(
            guild, gcat, C.GAM_NEWS, errors,
            overwrites={**verified_ows(guild, send=False), **psows})
        try:
            g_free_games = await _ensure_free_games_channel(guild)
        except Exception as ex:
            errors.append(f"قناة الألعاب المجانية: {ex}")
            g_free_games = None
        await _order_channels([g_chat, g_news, g_free_games])
        for e, gn in C.GAMES:
            nm = f"{e} {gn}"
            game_category = await ensure_category(
                guild, nm, {**verified_ows(guild), **sows}, errors)
            if game_category:
                game_categories.append(game_category)
                game_chat = await ensure_text(guild, game_category, C.GCH_CHAT, errors)
                game_clips = await ensure_text(
                    guild, game_category, C.GCH_CLIPS, errors,
                    overwrites=media_ows(guild))
                await _order_channels([game_chat, game_clips])
    else:
        g_chat = await ensure_text(guild, gcat, C.GAM_CHAT, errors)
        g_news = await ensure_text(
            guild, gcat, C.GAM_NEWS, errors,
            overwrites={**verified_ows(guild, send=False), **psows})
        try:
            g_free_games = await _ensure_free_games_channel(guild)
        except Exception as ex:
            errors.append(f"قناة الألعاب المجانية: {ex}")
            g_free_games = None
        # الروومات الديناميكية (فويس الفرق) تتولد في Community — نحافظ على ترتيب
        # أي فويس قديمة موجودة في Gaming فقط لو كانت موجود أصلًا.
        gaming_voices = sorted(
            list(gcat.voice_channels) if gcat is not None else [],
            key=lambda channel: channel.position,
        )
        await _order_channels([
            g_chat, g_news, g_free_games, *gaming_voices,
        ])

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
        if category_name == C.CAT_GAMING and game_categories:
            ordered_categories.extend(game_categories)
    try:
        await _bulk_order_positions(
            guild, [ordered_categories], reason="/setup — ترتيب أقسام الصنّاع وبقية الأقسام",
        )
    except Exception as ex:
        errors.append(f"ترتيب الأقسام: {ex}")

    # ── 14) التدقيق النهائي — «مفيش أخطاء صامتة»: فحص الخطة المعتمدة + إعادة فرض الصلاحيات ──
    try:
        audit = await final_structure_audit(guild, cats, errors)
    except Exception as ex:
        errors.append(f"التدقيق النهائي: {ex}")
        audit = {"misplaced": [], "fixed": 0, "errors": 1}

    total_channels = len(guild.channels)
    return created, errors, {
        "roles_created": created,
        "categories": len(guild.categories),
        "channels": total_channels,
        "planned_channels": sum(len(chs) for chs in C.CATEGORY_CHANNEL_PLAN.values()),
        "audit_misplaced": audit["misplaced"],
        "audit_fixed": audit["fixed"],
        "audit_errors": audit["errors"],
        "stream_channels_deleted": deleted_stream_channels,
        "streamers_synced": streamers_synced,
        "streamer_channels": streamer_channel_count,
        "trap": trap.mention if trap else "❌",
        "verify": verify_ch.mention if verify_ch else "❌",
        "roles_panel": roles_ch.mention if roles_ch else "❌",
    }


# ── /fixperms — إرجاع أي صلاحية اتلخبطت ──
# ══════════════════════ منظومة الستريمرز (Multi-Streamer Hub) ══════════════════════
streamer_audit_cmd = _streamers_subsystem.components.streamer_audit_cmd
bot.tree.add_command(streamer_audit_cmd)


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
    rows = streamer_hub_sync.categories(C.DB_FILE, guild.id, ordered=True)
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


# Moving/archiving old creator channels is an explicit staging-reviewed opt-in.
_STREAMER_AUTO_ARCHIVE_ENABLED = C.STREAMER_AUTO_ARCHIVE_ENABLED


async def _recorded_channel_missing(guild: discord.Guild, channel_id: int) -> bool | None:
    """تأكيد الغياب الفعلي عبر fetch_channel (معيار H6): دقة الكاش ليست دليلًا.

    ترجع True فقط عند تأكيد discord.NotFound، وFalse إذا المورد موجود، وNone
    إذا كانت النتيجة مجهولة (خطأ شبكة/HTTP) — المجهول يوقف المزامنة بأمان
    بدل إنشاء بديل مكرر فوق مورد ما زال موجودًا.
    """
    if guild.get_channel(channel_id) is not None:
        return False
    try:
        await guild.fetch_channel(channel_id)
    except discord.NotFound:
        return True
    except Exception:
        return None
    return False


async def _sync_streamer_platform_channels(
    guild: discord.Guild,
    user_id: int,
    member: discord.Member | None = None,
) -> list[str]:
    """Synchronize creator channels through durable snapshot-checked intents."""
    if guild is None:
        return ["السيرفر غير متاح؛ لم نغيّر قاعدة البيانات أو Discord"]
    errors: list[str] = []
    try:
        snapshot = await asyncio.to_thread(
            streamer_hub_sync.creator_snapshot, C.DB_FILE, guild.id, user_id,
        )
    except Exception as ex:
        log.exception("Could not read streamer sync snapshot")
        return [f"تعذّرت قراءة snapshot الصانع؛ لم نغيّر القنوات: {ex}"]
    row = snapshot[0]
    if not row:
        return [f"لا يوجد سجل صانع محتوى للعضو {user_id}"]
    platforms_json, previous_category_id, previous_live_id, previous_yt_id, previous_fans_id = (
        row[9], row[3], row[4], row[5], row[6],
    )
    try:
        platforms = streamer_audit.parse_platforms(platforms_json, set(C.PLATFORM_META))
    except (ValueError, TypeError):
        return ["بيانات المنصات غير صالحة أو ملتبسة؛ لم نغيّر قنوات | Invalid platform data; no changes"]
    existing_rows = tuple(
        (saved[2], saved[3], saved[4], saved[5]) for saved in snapshot[1]
    )
    if previous_category_id:
        category_missing = await _recorded_channel_missing(guild, previous_category_id)
        if category_missing is None:
            return ["قسم الصانع المسجل غير ظاهر ونتيجته مجهولة؛ لم نُنشئ بديلًا | Recorded category outcome unknown"]
        if category_missing is False and not isinstance(
                guild.get_channel(previous_category_id), discord.CategoryChannel):
            return ["قسم الصانع المسجل نوعه غير متوقع؛ راجعه دون تعديل | Recorded category type mismatch"]
        # NotFound مؤكد → نكمل: المزامنة ستنشئ القسم البديل وتصلح المرجع في القاعدة.
    recorded_ids = {channel_id for _platform, _kind, channel_id, _active in existing_rows}
    recorded_ids.update(value for value in (previous_live_id, previous_yt_id, previous_fans_id) if value)
    for channel_id in sorted(recorded_ids):
        channel_missing = await _recorded_channel_missing(guild, channel_id)
        if channel_missing is None:
            return ["قناة صانع مسجلة غير ظاهرة ونتيجتها مجهولة؛ لم نُنشئ بديلًا | Recorded channel outcome unknown"]
        if channel_missing is False and not isinstance(guild.get_channel(channel_id), discord.TextChannel):
            return ["قناة صانع مسجلة نوعها غير متوقع؛ راجعها دون تعديل | Recorded channel type mismatch"]
    member = member or guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except Exception as ex:
            return [f"تعذّر العثور على صاحب الحساب {user_id}: {ex}"]

    target_category_name = _creator_category_name(member, user_id)
    previous_category = guild.get_channel(previous_category_id) if previous_category_id else None
    if not isinstance(previous_category, discord.CategoryChannel):
        previous_category = None
    matching_categories = [item for item in guild.categories
                           if C.normalize_discord_name(item.name) == C.normalize_discord_name(target_category_name)]
    if len(matching_categories) > 1:
        return ["أقسام الصانع متكررة؛ راجعها دون تعديل | Ambiguous creator categories"]
    # A creator category embeds the full user ID. If only the display name changed,
    # preserve its Discord identity and history instead of creating a second hub.
    is_recorded_creator_category = (previous_category is not None
                                    and _is_streamer_category_name(previous_category.name)
                                    and previous_category.name.endswith(f" · {user_id}"))
    if is_recorded_creator_category:
        if matching_categories and matching_categories[0].id != previous_category.id:
            return ["يوجد قسم آخر باسم الصانع الجديد؛ لم نغيّر الأقسام | Ambiguous creator category"]
        category = previous_category
    else:
        category = matching_categories[0] if matching_categories else None
    if category is not None and await asyncio.to_thread(
        streamer_hub_sync.category_owned_by_other, C.DB_FILE, category.id, guild.id, user_id,
    ):
        return ["القسم مسجل لصانع آخر؛ لم نغيّره | Category belongs to another creator"]

    resource_keys = [
        f"creator:{user_id}",
        f"category-name:{C.normalize_discord_name(target_category_name)}",
    ]
    for category_id in {previous_category_id, getattr(category, "id", None)} - {None, 0}:
        resource_keys.append(f"category:{category_id}")
    resource_keys.extend(f"channel:{channel_id}" for channel_id in recorded_ids)
    try:
        token = await asyncio.to_thread(
            streamer_hub_sync.reserve, C.DB_FILE, guild.id, user_id, "sync", snapshot,
            resource_keys, snapshot_kind="creator",
        )
    except streamer_hub_sync.Conflict as ex:
        return [f"يوجد تعارض أو محاولة سابقة غير محسومة؛ لم نكرر أي طلب Discord: {ex}"]
    except Exception as ex:
        log.exception("Streamer effect-intent schema unavailable; sync stopped before Discord mutation")
        return [f"لم تُنفّذ مزامنة القنوات؛ راجع migration phase15 قبل أي طلب Discord: {ex}"]

    async def mark_unknown(reason: str) -> None:
        try:
            await asyncio.to_thread(
                streamer_hub_sync.mark_unknown, C.DB_FILE, guild.id, token, reason,
            )
        except Exception:
            # A still-reserved intent also permanently blocks automatic retries.
            log.exception("Could not mark streamer effect unknown; reserved fence remains")

    def uncertain(message: str) -> list[str]:
        return [f"{message}؛ نتيجة Discord غير مؤكدة، أوقفنا المحاولة للمراجعة اليدوية"]

    expected_category_ows = stream_channel_ows(guild)
    if category is None:
        try:
            category = await guild.create_category(
                target_category_name,
                overwrites=expected_category_ows,
                reason=f"إنشاء قسم {target_category_name} لصانع محتوى معتمد",
            )
        except Exception as ex:
            await mark_unknown(f"category create response uncertain: {ex}")
            return uncertain(f"تعذّر إنشاء قسم {target_category_name}: {ex}")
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
                await mark_unknown(f"category edit response uncertain: {ex}")
                return uncertain(f"قسم {target_category_name}: تعذّر مزامنة الإعدادات: {ex}")
    if (category.name != target_category_name
            or dict(getattr(category, "overwrites", {}) or {}) != expected_category_ows):
        await mark_unknown("category verification failed after Discord request")
        return uncertain(f"قسم {target_category_name} لم يجتز التحقق من الاسم أو الصلاحيات")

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
    ensured_ids: dict[tuple[str, str], int] = {}
    ordered_channels: list[discord.TextChannel] = []
    upserts: list[tuple[str, str, int]] = []
    inactive: list[tuple[str, str]] = []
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
            conflict |= await asyncio.to_thread(
                streamer_hub_sync.channel_mapping_owned_by_other, C.DB_FILE, channel.id,
                guild.id, user_id, platform, kind,
            )
            conflict |= await asyncio.to_thread(
                streamer_hub_sync.legacy_channel_owned_by_other, C.DB_FILE, channel.id,
                guild.id, user_id,
            )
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
                await mark_unknown(f"channel create response uncertain ({platform}/{kind}): {ex}")
                return uncertain(f"{target_name}: تعذّر إنشاء القناة: {ex}")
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
                    await mark_unknown(f"channel edit response uncertain ({platform}/{kind}): {ex}")
                    return uncertain(f"{target_name}: تعذّر إصلاح القناة: {ex}")
        if (channel.category_id != category.id or channel.name != target_name
                or (channel.topic or "") != topic
                or dict(getattr(channel, "overwrites", {}) or {})):
            await mark_unknown(f"channel verification uncertain ({platform}/{kind})")
            return uncertain(f"{target_name}: فشل التحقق من الاسم/القسم/الموضوع/الصلاحيات")
        upserts.append((platform, kind, channel.id))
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
        channel = guild.get_channel(channel_id)
        if isinstance(channel, discord.TextChannel):
            archived = await _archive_streamer_channel(
                guild, channel, user_id, platform, kind, errors,
            )
            if not archived:
                await mark_unknown(f"archive result uncertain for channel {channel_id}")
                return errors + uncertain(f"تعذّرت أرشفة القناة {channel_id}")
            inactive.append((platform, kind))

    # ترحيل القناة العامة القديمة لصانع المحتوى إلى أرشيف مخفي دون حذف المحادثات أو الرسائل.
    known_ids = {channel_id for _platform, _kind, channel_id, _active in existing_rows}
    for legacy_id in {previous_live_id, previous_yt_id, previous_fans_id} - {None, 0}:
        if legacy_id in known_ids or legacy_id in ensured_ids.values():
            continue
        legacy_channel = guild.get_channel(legacy_id)
        if isinstance(legacy_channel, discord.TextChannel) and not _STREAMER_AUTO_ARCHIVE_ENABLED:
            retirement_pending = True
            errors.append("قناة قديمة تحتاج مراجعة؛ لم تُنقل | Review legacy channel")
            continue
        if isinstance(legacy_channel, discord.TextChannel):
            archived = await _archive_streamer_channel(
                guild, legacy_channel, user_id, "legacy", "hub", errors,
            )
            if not archived:
                await mark_unknown(f"legacy archive result uncertain for channel {legacy_id}")
                return errors + uncertain(f"تعذّرت أرشفة القناة القديمة {legacy_id}")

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
        shared_legacy_category = await asyncio.to_thread(
            streamer_hub_sync.category_shared, C.DB_FILE, guild.id, previous_category.id, user_id,
        )
        if shared_legacy_category:
            log.info(
                "إرجاء تنظيف القسم القديم %s حتى تنتقل بقية حساباته إلى أقسامها الخاصة",
                previous_category.name,
            )
        else:
            for old_channel in list(previous_category.text_channels):
                archived = await _archive_streamer_channel(
                    guild, old_channel, user_id, "legacy", "category", errors,
                )
                if not archived:
                    await mark_unknown(f"legacy category channel archive uncertain: {old_channel.id}")
                    return errors + uncertain(f"تعذّرت أرشفة القناة القديمة {old_channel.id}")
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
                    await mark_unknown(f"legacy channel edit response uncertain: {ex}")
                    return uncertain(f"تعذّر نقل القناة القديمة {old_channel.name}: {ex}")
            if not previous_category.channels:
                try:
                    await previous_category.delete(
                        reason="إزالة القسم العام القديم بعد نقل كل صانع إلى قسمه الخاص",
                    )
                except Exception as ex:
                    await mark_unknown(f"legacy category delete response uncertain: {ex}")
                    return uncertain(f"تعذّر إزالة القسم القديم {previous_category.name}: {ex}")

    if ordered_channels:
        try:
            await _order_channels(ordered_channels)
        except Exception as ex:
            await mark_unknown(f"channel ordering response uncertain: {ex}")
            return uncertain(f"ترتيب قنوات الصانع {user_id}: {ex}")

    live_id = next((ensured_ids[(platform, "live")]
                    for platform in C.PLATFORM_META if (platform, "live") in ensured_ids), None)
    youtube_id = ensured_ids.get(("youtube", "videos"))
    creator_update = None if retirement_pending else (category.id, live_id, youtube_id, live_id)
    try:
        saved = await asyncio.to_thread(
            streamer_hub_sync.finish_sync, C.DB_FILE, guild.id, user_id, token, snapshot,
            upserts=tuple(upserts), inactive=tuple(inactive), creator_update=creator_update,
        )
    except streamer_hub_sync.OutcomeUnknown as ex:
        return uncertain(str(ex))
    except Exception as ex:
        log.exception("Streamer sync database finalization uncertain")
        return uncertain(f"تعذّر تأكيد حفظ مزامنة الصانع: {ex}")
    if not saved:
        return uncertain("تغيّر snapshot قاعدة بيانات الصانع أثناء طلبات Discord؛ راجع Discord والقاعدة")
    return errors


async def create_streamer_hub(
    guild: discord.Guild, user_id: int, *, refresh_select: bool = True,
) -> str:
    """Register a creator and synchronize roles/channels through durable intents.

    عقد النتائج:
    - البادئة "❌" = لم يُعدَّل شيء في Discord قبل الفشل — من الآمن إعادة الطلب
      إلى pending وإعادة المحاولة لاحقًا (مثال: مخطط phase15 مفقود، رتبة الصانع غير موجودة).
    - البادئة "⚠️" = نتيجة غير مؤكدة أو حجزًا قائمًا — يبقى الطلب approving للمراجعة
      اليدوية ولا يُعاد تلقائيًا لتجنب تكرار آثار Discord جزئية.
    """
    if guild is None:
        return "❌ الأمر متاح داخل السيرفر فقط."
    try:
        ready = await asyncio.to_thread(streamer_hub_sync.protocol_ready, C.DB_FILE)
        if not ready:
            return "❌ مزامنة الصانع متوقفة بأمان؛ مخطط phase15 مفقود أو مختلف ويحتاج مراجعة. لم نغيّر Discord ويمكن إعادة الاعتماد بعد إصلاح المخطط."
        if await asyncio.to_thread(streamer_hub_sync.creator_blocked, C.DB_FILE, guild.id, user_id):
            return "⚠️ توجد محاولة Discord محجوزة أو نتيجتها مجهولة؛ لا إعادة تلقائية، راجعها يدويًا."
    except Exception as ex:
        return f"❌ تعذّرت قراءة حالة مزامنة الصانع؛ لم يُعدّل شيء في Discord ويمكن إعادة المحاولة: {ex}"
    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except Exception:
            return "❌ مقدرتش ألاقي العضو في السيرفر."

    try:
        role_snapshot = await asyncio.to_thread(
            streamer_hub_sync.creator_snapshot, C.DB_FILE, guild.id, user_id,
        )
    except Exception as ex:
        return f"❌ تعذّرت قراءة snapshot الصانع؛ لم يُعدّل شيء في Discord ويمكن إعادة المحاولة: {ex}"
    previous_role_id = role_snapshot[0][2] if role_snapshot[0] else 0
    display_name = (member.display_name or member.name or f"creator-{user_id}").strip()
    role_slug = re.sub(r"[^\w-]+", "-", display_name, flags=re.UNICODE).strip("-")[:18]
    role_slug = role_slug or f"creator-{user_id}"
    follower_role_name = f"💖・محبي-{role_slug}-{user_id % 10000:04d}｜Fans"
    role_catalog = None
    try:
        followers_role = guild.get_role(previous_role_id) if previous_role_id else None
        if previous_role_id and followers_role is None:
            role_catalog = await _fetch_guild_roles(guild)
            followers_role = _role_from_list(role_catalog, role_id=previous_role_id)
        try:
            streamer_role = get_role(guild, C.STREAMER_ROLE)
        except Exception:
            streamer_role = None
        if C.STREAMER_ROLE and streamer_role is None:
            if role_catalog is None:
                role_catalog = await _fetch_guild_roles(guild)
            streamer_role = _role_from_list(role_catalog, name=C.STREAMER_ROLE)
    except Exception as ex:
        return f"❌ تعذّر التحقق من الأدوار المسجلة؛ لم يُعدّل شيء في Discord ويمكن إعادة المحاولة: {ex}"
    if C.STREAMER_ROLE and streamer_role is None:
        return "❌ رتبة صانع المحتوى غير موجودة؛ راجع إعداد السيرفر قبل الاعتماد. لم يُعدّل شيء في Discord ويمكن إعادة المحاولة بعد إنشاء الرتبة."
    if streamer_role:
        try:
            member = await guild.fetch_member(user_id)
        except Exception as ex:
            return f"❌ تعذّر تحديث حالة العضو قبل منح رتبة الصانع؛ لم يُعدّل شيء في Discord ويمكن إعادة المحاولة: {ex}"

    resource_keys = [f"creator:{user_id}"]
    if previous_role_id:
        resource_keys.append(f"role:{previous_role_id}")
    try:
        role_token = await asyncio.to_thread(
            streamer_hub_sync.reserve, C.DB_FILE, guild.id, user_id, "register_role",
            role_snapshot, resource_keys, snapshot_kind="creator",
        )
    except streamer_hub_sync.Conflict as ex:
        return f"⚠️ تغيّر سجل الصانع أو توجد محاولة غير محسومة؛ لم نكرر Discord: {ex}"
    except Exception as ex:
        return f"❌ لم يبدأ تسجيل الرتبة ولا أي تعديل Discord؛ راجع migration phase15 أولًا ثم أعد المحاولة: {ex}"

    async def leave_role_unknown(reason: str) -> None:
        try:
            await asyncio.to_thread(
                streamer_hub_sync.mark_unknown, C.DB_FILE, guild.id, role_token, reason,
            )
        except Exception:
            log.exception("Follower role effect remains reserved after uncertain result")

    if followers_role is None:
        try:
            followers_role = await guild.create_role(
                name=follower_role_name,
                colour=discord.Colour(0xE74C3C),
                mentionable=False,
                reason=f"إنشاء رتبة متابعي صانع المحتوى {member}",
            )
        except Exception as ex:
            await leave_role_unknown(f"follower role create response uncertain: {ex}")
            return f"⚠️ نتيجة إنشاء رتبة المتابعين غير مؤكدة؛ راجعها قبل أي إعادة: {ex}"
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
                await leave_role_unknown(f"follower role edit response uncertain: {ex}")
                return f"⚠️ نتيجة إصلاح رتبة المتابعين غير مؤكدة؛ راجعها قبل أي إعادة: {ex}"

    if streamer_role and streamer_role not in member.roles:
        try:
            await member.add_roles(streamer_role, reason="اعتماد صانع محتوى")
        except Exception as ex:
            await leave_role_unknown(f"streamer role grant response uncertain: {ex}")
            return f"⚠️ نتيجة منح رتبة الصانع غير مؤكدة؛ راجعها قبل أي إعادة: {ex}"

    try:
        stored = await asyncio.to_thread(
            streamer_hub_sync.finish_role_registration, C.DB_FILE, guild.id,
            user_id, role_token, role_snapshot, followers_role.id,
        )
    except streamer_hub_sync.OutcomeUnknown as ex:
        return f"⚠️ قد تكون الرتبة تغيّرت وتعذّر تأكيد SQLite؛ راجعها قبل أي إعادة: {ex}"
    except Exception as ex:
        return f"⚠️ تعذّر تأكيد تسجيل رتبة الصانع؛ لا تعِد المحاولة قبل المراجعة: {ex}"
    if not stored:
        return "⚠️ تغيّر snapshot الصانع بعد تغيير Discord؛ لم نتابع، ومطلوب فحص يدوي."

    sync_errors = await _sync_streamer_platform_channels(guild, user_id, member)
    if sync_errors:
        if refresh_select:
            await refresh_streamer_select(guild)
        return (
            f"⚠️ تم اعتماد {member.mention}، لكن مزامنة قنوات المنصات غير مكتملة:\n"
            + "\n".join(f"• {error}" for error in sync_errors[:5])
        )

    active_channels = await asyncio.to_thread(streamer_accounts.active_channels, C.DB_FILE, guild.id, user_id)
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
    """Retire orphan categories behind category/channel resource reservations."""
    streamer_rows = await asyncio.to_thread(streamer_hub_sync.categories, C.DB_FILE, guild.id)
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
        category_channels = list(category.channels)
        channel_ids = tuple(channel.id for channel in category_channels)
        try:
            snapshot = await asyncio.to_thread(
                streamer_hub_sync.category_snapshot, C.DB_FILE, guild.id, category.id, channel_ids,
            )
            creator_refs, channel_refs = snapshot
            if creator_refs:
                errors.append(f"{category.name}: توجد مراجع صانع للقسم أو قنواته؛ لم نعدّله")
                continue
            if any(row[5] for row in channel_refs):
                errors.append(f"{category.name}: توجد قنوات نشطة مسجلة لصانع؛ لم نؤرشفها")
                continue
            resources = [f"category:{category.id}"]
            resources.extend(f"channel:{channel.id}" for channel in category_channels)
            token = await asyncio.to_thread(
                streamer_hub_sync.reserve, C.DB_FILE, guild.id, 0, "retire_category",
                snapshot, resources, snapshot_kind="category", resource_id=category.id,
                snapshot_channel_ids=channel_ids,
            )
        except streamer_hub_sync.Conflict as ex:
            errors.append(f"{category.name}: تغيّرت مراجع القسم؛ لم نعدّله | {ex}")
            continue
        except Exception as ex:
            errors.append(f"{category.name}: تعذّر إنشاء حجز آمن؛ لم نعدّل القسم: {ex}")
            continue

        uncertain = False
        for channel in list(category.text_channels):
            if C.normalize_discord_name(channel.name) in retired_names:
                # The old fixed channel did not delete; keep it untouched.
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
                uncertain = True
                errors.append(f"أُوقفت متابعة القسم {category.name} بعد نتيجة أرشفة غير مؤكدة")
                break

        if not uncertain:
            for channel in list(category.channels):
                if isinstance(channel, discord.TextChannel):
                    continue
                if archive_category is None:
                    errors.append(f"{channel.name}: لا يوجد قسم عمليات لنقل القناة القديمة")
                    try:
                        await channel.edit(overwrites=archive_ows)
                    except Exception as ex:
                        uncertain = True
                        errors.append(f"نتيجة إخفاء القناة {channel.name} غير مؤكدة: {ex}")
                        break
                    continue
                try:
                    await channel.edit(
                        name=f"🗄️・legacy-stream-{channel.id}"[:100],
                        category=archive_category,
                        overwrites=archive_ows,
                        reason="نقل قناة قديمة بعد فصل أقسام صنّاع المحتوى",
                    )
                except Exception as ex:
                    uncertain = True
                    errors.append(f"نتيجة نقل القناة القديمة {channel.name} غير مؤكدة؛ لم نعد المحاولة: {ex}")
                    break

        if not uncertain:
            if not category.channels:
                try:
                    await category.delete(
                        reason="إزالة قسم بث قديم بلا صانع محتوى معتمد",
                    )
                except Exception as ex:
                    uncertain = True
                    errors.append(f"نتيجة حذف القسم {category.name} غير مؤكدة؛ راجع قبل الإعادة: {ex}")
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
                    uncertain = True
                    errors.append(f"نتيجة إخفاء القسم {category.name} غير مؤكدة؛ لم نكرر الطلب: {ex}")

        if uncertain:
            try:
                await asyncio.to_thread(
                    streamer_hub_sync.mark_unknown, C.DB_FILE, guild.id, token,
                    "Discord category/channel effect returned an ambiguous result",
                )
            except Exception:
                log.exception("Orphan streamer category remains reserved after an uncertain effect")
            continue
        try:
            finished = await asyncio.to_thread(
                streamer_hub_sync.finish_resource, C.DB_FILE, guild.id, token, snapshot,
                snapshot_kind="category", resource_id=category.id,
                snapshot_channel_ids=channel_ids,
            )
        except Exception as ex:
            errors.append(f"تغيّرت نتيجة القسم {category.name} أو تعذّر حفظها؛ مراجعة يدوية مطلوبة: {ex}")
            continue
        if not finished:
            errors.append(f"تغيّر snapshot مراجع القسم {category.name} بعد Discord؛ مراجعة يدوية مطلوبة")


async def _reconcile_streamer_hubs(guild: discord.Guild) -> tuple[int, int, list[str]]:
    """Reconcile creators without holding SQLite transactions across Discord awaits."""
    errors: list[str] = []
    synced = 0
    try:
        creator_rows, _channel_snapshot = await asyncio.to_thread(
            streamer_hub_sync.guild_snapshot, C.DB_FILE, guild.id,
        )
    except Exception as ex:
        return 0, 0, [f"تعذّرت قراءة snapshot الستريمر؛ لم نغيّر Discord: {ex}"]
    creator_ids = [(row[1],) for row in creator_rows]
    for (user_id,) in creator_ids:
        result = await create_streamer_hub(guild, user_id, refresh_select=False)
        if result.startswith(("❌", "⚠️")):
            errors.append(result)
        else:
            synced += 1

    if not creator_ids:
        await _delete_legacy_stream_platform_channels(guild, errors)
        try:
            channel_rows = await asyncio.to_thread(
                streamer_hub_sync.guild_channels, C.DB_FILE, guild.id,
            )
        except Exception as ex:
            errors.append(f"تعذّرت قراءة قنوات الصنّاع القديمة: {ex}")
            channel_rows = []
        for user_id, platform, kind, channel_id in channel_rows:
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                errors.append(f"قناة الصانع {channel_id} غير ظاهرة؛ لم نعتبر cache miss حذفًا مؤكّدًا")
                continue
            try:
                snapshot = await asyncio.to_thread(
                    streamer_hub_sync.creator_snapshot, C.DB_FILE, guild.id, user_id,
                )
                token = await asyncio.to_thread(
                    streamer_hub_sync.reserve, C.DB_FILE, guild.id, user_id,
                    "stale_channel_archive", snapshot,
                    (f"creator:{user_id}", f"channel:{channel_id}"),
                    snapshot_kind="creator",
                )
            except streamer_hub_sync.Conflict as ex:
                errors.append(f"قناة {channel_id}: يوجد تعارض/أثر غير محسوم؛ لم نكرر الطلب | {ex}")
                continue
            except Exception as ex:
                errors.append(f"قناة {channel_id}: لم يُنشأ حجز آمن؛ لم تُؤرشف: {ex}")
                continue
            archive_errors: list[str] = []
            archived = await _archive_streamer_channel(
                guild, channel, user_id, platform, kind, archive_errors,
            )
            if not archived:
                try:
                    await asyncio.to_thread(
                        streamer_hub_sync.mark_unknown, C.DB_FILE, guild.id, token,
                        "orphan channel archive result uncertain",
                    )
                except Exception:
                    log.exception("Orphan streamer archive remains reserved")
                errors.extend(archive_errors or [f"قناة {channel_id}: نتيجة الأرشفة غير مؤكدة؛ مراجعة يدوية مطلوبة"])
                continue
            try:
                saved = await asyncio.to_thread(
                    streamer_hub_sync.finish_channel_deactivation, C.DB_FILE, guild.id,
                    user_id, token, snapshot, platform, kind,
                )
            except Exception as ex:
                errors.append(f"أُرشفت القناة {channel_id} لكن نتيجة SQLite غير مؤكدة؛ لا تعِد المحاولة: {ex}")
                continue
            if not saved:
                errors.append(f"أُرشفت القناة {channel_id} لكن تغيّر snapshot؛ مراجعة يدوية مطلوبة")

    await _retire_unreferenced_streamer_categories(guild, errors)
    try:
        channel_count = await asyncio.to_thread(streamer_hub_sync.active_count, C.DB_FILE, guild.id)
    except Exception as ex:
        errors.append(f"تعذّر حساب القنوات النشطة: {ex}")
        channel_count = 0
    return synced, channel_count, errors


async def remove_streamer_hub(guild: discord.Guild, user_id: int) -> str:
    """Archive creator channels and remove registry rows through one durable intent."""
    try:
        snapshot = await asyncio.to_thread(
            streamer_hub_sync.creator_snapshot, C.DB_FILE, guild.id, user_id,
        )
    except Exception as ex:
        return f"⚠️ تعذّرت قراءة سجل الصانع؛ لم نغيّر Discord: {ex}"
    row = snapshot[0]
    if not row:
        return "❌ مفيش سجل صانع محتوى للعضو ده."
    followers_role_id, *legacy_ids = (row[2], row[4], row[5], row[6])
    channel_rows = tuple((saved[2], saved[3], saved[4]) for saved in snapshot[1])
    mapped_ids = {channel_id for _platform, _kind, channel_id in channel_rows}
    role_catalog = None
    try:
        followers_role = guild.get_role(followers_role_id) if followers_role_id else None
        if followers_role_id and followers_role is None:
            role_catalog = await _fetch_guild_roles(guild)
            followers_role = _role_from_list(role_catalog, role_id=followers_role_id)
        try:
            streamer_role = get_role(guild, C.STREAMER_ROLE)
        except Exception:
            streamer_role = None
        if C.STREAMER_ROLE and streamer_role is None:
            if role_catalog is None:
                role_catalog = await _fetch_guild_roles(guild)
            streamer_role = _role_from_list(role_catalog, name=C.STREAMER_ROLE)
    except Exception as ex:
        return f"⚠️ تعذّر التحقق من الرتب قبل الإزالة؛ لم نغيّر Discord أو SQLite: {ex}"
    member = None
    if streamer_role:
        try:
            member = await guild.fetch_member(user_id)
        except Exception as ex:
            return f"⚠️ تعذّر تحديث العضو قبل الإزالة؛ لم نغيّر Discord أو SQLite: {ex}"
    resource_keys = [f"creator:{user_id}"]
    if row[3]:
        resource_keys.append(f"category:{row[3]}")
    resource_keys.extend(f"channel:{channel_id}" for _platform, _kind, channel_id in channel_rows)
    resource_keys.extend(f"channel:{channel_id}" for channel_id in legacy_ids if channel_id)
    if followers_role_id:
        resource_keys.append(f"role:{followers_role_id}")
    try:
        token = await asyncio.to_thread(
            streamer_hub_sync.reserve, C.DB_FILE, guild.id, user_id, "remove", snapshot,
            resource_keys, snapshot_kind="creator",
        )
    except streamer_hub_sync.Conflict as ex:
        return f"⚠️ يوجد تعارض أو أثر Discord غير محسوم؛ لم نكرر الطلب: {ex}"
    except Exception as ex:
        return f"⚠️ لم تبدأ الإزالة؛ راجع migration phase15 أولًا، ولم نغيّر Discord: {ex}"

    async def leave_unknown(reason: str) -> None:
        try:
            await asyncio.to_thread(
                streamer_hub_sync.mark_unknown, C.DB_FILE, guild.id, token, reason,
            )
        except Exception:
            log.exception("Streamer removal remains reserved after an uncertain effect")

    for platform, kind, channel_id in channel_rows:
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            await leave_unknown(f"recorded channel {channel_id} unavailable in cache")
            return ("⚠️ قناة مسجلة غير ظاهرة؛ لم نعتبر cache miss دليلًا على غيابها. "
                    "الأثر محفوظ للمراجعة اليدوية قبل أي إعادة.")
        archive_errors: list[str] = []
        archived = await _archive_streamer_channel(
            guild, channel, user_id, platform, kind, archive_errors,
        )
        if not archived:
            await leave_unknown(f"archive result uncertain for channel {channel_id}")
            return (
                "⚠️ لم تكتمل أرشفة القنوات؛ قد تكون تغييرات Discord حدثت. "
                "راجعها قبل إعادة المحاولة.\n"
                + "\n".join(f"• {error}" for error in archive_errors[:5])
            )

    for channel_id in {cid for cid in legacy_ids if cid} - mapped_ids:
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            await leave_unknown(f"legacy channel {channel_id} unavailable in cache")
            return "⚠️ قناة قديمة مسجلة غير ظاهرة؛ راجع الحالة يدويًا قبل إعادة المحاولة."
        archive_errors: list[str] = []
        archived = await _archive_streamer_channel(
            guild, channel, user_id, "legacy", "hub", archive_errors,
        )
        if not archived:
            await leave_unknown(f"legacy archive result uncertain for channel {channel_id}")
            return (
                "⚠️ لم تكتمل أرشفة قناة قديمة؛ قد تكون تغييرات Discord حدثت. "
                "راجعها قبل إعادة المحاولة.\n"
                + "\n".join(f"• {error}" for error in archive_errors[:5])
            )

    if followers_role:
        try:
            await followers_role.delete(reason="إزالة اعتماد صانع المحتوى بعد أرشفة القنوات")
        except Exception as ex:
            await leave_unknown(f"follower role delete response uncertain: {ex}")
            return f"⚠️ نتيجة حذف رتبة المتابعين غير مؤكدة؛ راجع Discord قبل أي إعادة: {ex}"
    if member and streamer_role and streamer_role in member.roles:
        try:
            await member.remove_roles(streamer_role, reason="إزالة اعتماد صانع محتوى")
        except Exception as ex:
            await leave_unknown(f"streamer role removal response uncertain: {ex}")
            return f"⚠️ نتيجة سحب رتبة الصانع غير مؤكدة؛ راجع Discord قبل أي إعادة: {ex}"

    try:
        removed_record = await asyncio.to_thread(
            streamer_hub_sync.finish_creator_removal, C.DB_FILE, guild.id, user_id, token, snapshot,
        )
    except streamer_hub_sync.OutcomeUnknown as ex:
        return f"⚠️ قد تكون تغييرات Discord حدثت وتعذّر تأكيد حذف السجل؛ مراجعة يدوية مطلوبة: {ex}"
    except Exception as ex:
        return f"⚠️ تعذّر تأكيد حذف سجل الصانع بعد تغييرات Discord؛ لا تعِد المحاولة قبل المراجعة: {ex}"
    if not removed_record:
        return ("⚠️ تغيّر سجل الصانع أثناء الإزالة؛ قد تكون تغييرات Discord حدثت. "
                "راجع الحالة قبل المحاولة | State changed; review required.")

    for platform in C.PLATFORM_META:
        STREAM_DUE.pop((guild.id, user_id, platform), None)
        STREAM_FAILS.pop((guild.id, user_id, platform), None)

    _synced, _active_count, cleanup_errors = await _reconcile_streamer_hubs(guild)
    await refresh_streamer_select(guild)
    result = (
        "✅ اتشال اعتماد صانع المحتوى. أُرشفت قنواته للطاقم فقط مع الحفاظ على سجلها؛ "
        "وعند إزالة آخر صانع يُحذف أو يُخفى أي قسم بث قديم لا يرتبط بصانع معتمد."
    )
    if cleanup_errors:
        result += "\n⚠️ بعض القنوات القديمة تحتاج إصلاح صلاحيات أو مراجعة؛ لا تُعد المحاولة عمياء."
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
















_GR_MODE_AR_SHORT = {
    "general": "عام",
    "squad": "سكواد",
    "trio": "تريو",
    "duo": "ديو",
    "solo": "سولو",
}
















lfg_interest_cmd = _rooms_subsystem.components.lfg_interest_cmd
bot.tree.add_command(lfg_interest_cmd)

game_room_audit_cmd = _rooms_subsystem.components.game_room_audit_cmd
bot.tree.add_command(game_room_audit_cmd)


game_room_intents_cmd = _rooms_subsystem.components.game_room_intents_cmd
bot.tree.add_command(game_room_intents_cmd)


_ROOM_BACKFILL_PREVIEW_LIMIT = 12








game_room_prepare_cmd = _rooms_subsystem.components.game_room_prepare_cmd
bot.tree.add_command(game_room_prepare_cmd)









game_room_recover_cmd = _rooms_subsystem.components.game_room_recover_cmd
bot.tree.add_command(game_room_recover_cmd)








































_GR_BTN_CD: dict[tuple[int, int], float] = {}




# ── واجهات روومات الألعاب الذكية (روم عام لكل الألعاب + سحب تلقائي للعبة المفتوحة) ──


























gameroom_cmd = _rooms_subsystem.components.gameroom_cmd
bot.tree.add_command(gameroom_cmd)


# ══════════════════════ الخبرة (شات + فويس) ══════════════════════
XP_COOLDOWN = {}   # (guild, user) -> ts
VOICE_XP = {}      # (guild, user) -> ts
CHAT_XP_COOLDOWN = C.CHAT_XP_COOLDOWN


def db_add_xp(guild_id, user_id, amount) -> tuple:
    """يضيف/يخصم خبرة إجمالية (ويسجّل الإضافات الموجبة في الشهري والأسبوعي) ويرجع (old, new)."""
    now = C.now_cairo()
    return xp_store.adjust(C.DB_FILE, guild_id, user_id, amount,
                           now.strftime("%Y-%m"), now.strftime("%G-W%V"))


async def award_xp_async(guild: discord.Guild, member: discord.Member, amount: int) -> tuple[int, int]:
    """مسار موحّد لمنح الخبرة: يحدّث XP + الشهري/الأسبوعي + يمنح رتب المستوى التلقائية عند الترقية."""
    old, new = await _give_passive_xp(guild.id, member.id, amount)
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
        st = daily_claim.read_streak(_db, member.guild.id, member.id)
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


def _progression_roles_to_remove(held_names, target_name):
    """أسماء رتب السلّم التي تُزال عند بلوغ العضو target_name.

    تُزال فقط الرتب الأدنى من الهدف في ترتيب السلّم. رتبة يحملها العضو أعلى من
    الهدف المحسوب (مثلًا بعد رفع صعوبة منحنى XP فانخفض مستواه المحسوب) تُحفظ —
    مزامنة الرتب لا تشطب تقدمًا مكتسبًا بشكل مشروع، والإزالة تبقى قرارًا
    إداريًا يدويًا عند الحاجة. Gamer رتبة أساسية دائمة ولا تُزال أبدًا.
    """
    order = C.PROGRESSION_ROLE_NAMES
    if target_name not in order:
        return []
    target_idx = order.index(target_name)
    if target_idx <= 0:
        return []
    return [name for name in order[:target_idx]
            if name != C.GAMER_ROLE and name in held_names]


async def grant_level_roles(member: discord.Member, new_level: int) -> list[str]:
    """سلّم الترقي التلقائي الذكي بالمستويات + الاستمرارية:
    🎮 Gamer (البداية عند التفعيل) ← ⚡ Active (L5 أو L3+استمرارية) ← 🔥 Veteran (L10 أو L8+استمرارية)
    ← 🦁 Brotherhood (L18 أو L15+استمرارية) ← 👑 Legend (L30 أو L25+استمرارية).
    يحتفظ برتبة Gamer ويمنح أعلى رتبة مستحقة، ثم يزيل بقية رتب السلّم فقط."""
    if member.bot or member.guild is None:
        return []
    target_name, _days_in, _streak_n = _compute_progression_rank(member, new_level)
    target_role = get_role(member.guild, target_name)
    me_top = member.guild.me.top_role if member.guild.me else None
    granted = []
    # Gamer is a permanent base role, separate from the highest progression role.
    base_role = get_role(member.guild, C.GAMER_ROLE)
    for role, name in ((base_role, C.GAMER_ROLE), (target_role, target_name)):
        if role is None or role in member.roles or name in granted or (me_top and role >= me_top):
            continue
        try:
            await member.add_roles(role, reason=f"سلّم الترقي التلقائي — مستوى {new_level}")
            granted.append(name)
        except Exception:
            log.exception("Unable to grant progression role %s", name)
    # Never remove a previous role if the replacement is unavailable or failed.
    if target_role is None or (me_top and target_role >= me_top):
        return granted
    if target_role not in member.roles and target_name not in granted:
        return granted
    lower_to_remove = []
    held_names = {role.name for role in member.roles}
    for rname in _progression_roles_to_remove(held_names, target_name):
        rr = get_role(member.guild, rname)
        if rr and rr in member.roles and (not me_top or rr < me_top):
            lower_to_remove.append(rr)
    if lower_to_remove:
        try:
            await member.remove_roles(*lower_to_remove, reason=f"ترقية سلّم المستوى إلى {target_name}")
        except Exception:
            log.exception("Unable to remove previous progression roles")
    return granted


def _levelup_target(guild, fallback):
    """روم الترقيات لو موجود — وإلا الروم الحالي."""
    ch = discord.utils.get(getattr(guild, "text_channels", []) or [],
                           name=C.CH_LEVELUP)
    return ch if isinstance(ch, discord.TextChannel) else fallback


async def _give_passive_xp(guild_id: int, user_id: int, amount: int):
    """Serialize an ordinary passive credit on a worker, with no network in SQLite."""
    now = C.now_cairo()
    return await asyncio.to_thread(xp_store.adjust, C.DB_FILE, guild_id, user_id, amount,
                                   now.strftime("%Y-%m"), now.strftime("%G-W%V"))


async def give_chat_xp(message: discord.Message, member: discord.Member):
    now = time.time()
    key = (message.guild.id, member.id)
    last = XP_COOLDOWN.get(key, 0)
    if now - last < CHAT_XP_COOLDOWN:
        return
    runtime_cache.bounded_store(XP_COOLDOWN, key, now, max_entries=4096)
    amount = random.randint(C.XP_MIN, C.XP_MAX)
    old, new = await _give_passive_xp(message.guild.id, member.id, amount)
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
                    # إصلاح L33: استثناء AFK بالمعرّف + بوابات الفويس المؤقت بالمعرّف المسجّل
                    # (الاسم احتياط فقط للسيرفرات القديمة قبل التعلّم)
                    _gcfg = get_cfg(guild.id)
                    _tv_join_id = _gcfg.get("temp_voice_join_channel_id")
                    if (vc == guild.afk_channel
                            or vc.name in (C.CH_AFK, C.CH_TEMP_VOICE)
                            or (_tv_join_id is not None and vc.id == _tv_join_id)):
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
                        runtime_cache.bounded_store(VOICE_XP, key, now, max_entries=2048)
                        amount = random.randint(C.XP_MIN, C.XP_MAX)
                        old, new = await _give_passive_xp(guild.id, m.id, amount)
                        if level_of(new) > level_of(old):
                            try:
                                await grant_level_roles(m, level_of(new))
                            except Exception:
                                pass
            except Exception as ex:
                log.warning("[voice-xp] guild %s: %s", guild.id, ex)
    except Exception as ex:
        log.exception("[voice-xp] cycle failed: %s", ex)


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
    now = C.now_cairo()
    try:
        claimed, old, new = await asyncio.to_thread(
            xp_actions.intro, C.DB_FILE, message.guild.id, member.id, time.time(), C.INTRO_XP_BONUS,
            now.strftime("%Y-%m"), now.strftime("%G-W%V"), message.id)
    except (connection.DatabaseError, OSError, ValueError, TypeError):
        log.exception("Intro reward outcome unknown")
        return
    if not claimed:
        return
    if level_of(new) > level_of(old):
        try:
            await grant_level_roles(member, level_of(new))
        except Exception:
            log.exception("Intro role update failed after commit")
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
    next_mid = datetime.combine(now.date() + timedelta(days=1),
                                datetime.min.time(), tzinfo=C.BOT_TZ)
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        status, streak, xp, shield_used, _old, new = await asyncio.to_thread(
            daily_claim.claim, C.DB_FILE, interaction.guild.id, interaction.user.id, now.date(),
            C.DAILY_BASE_XP, C.DAILY_STEP_XP, C.DAILY_MAX_XP, interaction.id)
    except (connection.DatabaseError, OSError, ValueError, TypeError) as ex:
        log.exception("Daily claim failed or outcome unknown")
        # إصلاح L35: رفض التاريخ المستقبلي (تراجع ساعة المضيف) له رسالة واضحة بدل رسالة
        # عامة مضللة — العضو يعرف السبب الحقيقي ومتى يعود.
        if isinstance(ex, ValueError) and "future" in str(ex):
            return await interaction.followup.send(
                "🕒 ساعة المضيف تراجعت عن آخر استلام مخزّن — المكافأة متاحة لما يتعدى "
                "التاريخ المخزّن. راجع مزوّد الاستضافة لتصحيح الساعة | Host clock behind last claim.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        return await interaction.followup.send(
            "⚠️ تعذّر تأكيد المكافأة؛ راجع رصيدك قبل المحاولة | Outcome unknown.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    if status == "already":
        e = discord.Embed(
            title="🎁 المكافأة اليومية — استلمتها النهارده!",
            description=(f"🔥 ستريكك الحالي: **{streak} يوم متواصل**\n"
                         f"📅 المكافأة الجاية: {C.discord_ts_full(next_mid)}\n"
                         "كمّل تشيك كل يوم عشان الخبرة تزيد!"),
            color=0xF1C40F)
        return await interaction.followup.send(embed=e, ephemeral=True,
                                               allowed_mentions=discord.AllowedMentions.none())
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
    await interaction.followup.send(embed=e, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


# ── 3) تم إلغاء أمر البحث عن فريق (/team / /lfg) — اللعب مباشر عبر روومات الألعاب الذكية ──
# ══════════════════════ لوحة إدارة الرومات الذكية (إنشاء + تعديل + تنسيق محتوى) ══════════════════════






















manage_rooms_cmd = _rooms_subsystem.components.manage_rooms_cmd
bot.tree.add_command(manage_rooms_cmd)


# ── 5) تقييم البائعين بالنجوم (Vouch) ──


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
    # إصلاح M10: خفض مع نافذة زمنية — كل حذف/تعديل رسالة كان يولّد إيمبدًا،
    # في سجل مشغول يرفع الرسايل وتحرق rate limits. نصف ثانية لكل قناة كافية
    # لتجميع الفيضان بلا فقدان سياق الحدث الأهم.
    now = time.monotonic()
    last = _SERVER_LOG_THROTTLE.get((guild.id, ch.id), 0.0)
    if now - last < 0.5:
        return
    runtime_cache.bounded_store(_SERVER_LOG_THROTTLE, (guild.id, ch.id), now,
                                max_entries=256)
    try:
        e = discord.Embed(title=title, description=desc, color=color,
                          timestamp=discord.utils.utcnow())
        await ch.send(embed=e)
    except Exception:
        pass


_SERVER_LOG_THROTTLE: dict[tuple[int, int], float] = {}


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
    runtime_cache.bounded_store(_FONT_CMAP_CACHE, path, cps, max_entries=16)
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
_IMG_ASSET_LOCK = threading.RLock()
_CARD_RENDER_CONDITION = threading.Condition()
_CARD_RENDER_ACTIVE = 0
_CARD_CACHE_CLEARING = False
# Card rendering allocates multiple image buffers. Limit simultaneous renders
# without blocking Discord's event loop; other to_thread work keeps its pool.
_CARD_RENDER_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="card-render")


def _run_card_render(func, args):
    global _CARD_RENDER_ACTIVE
    with _CARD_RENDER_CONDITION:
        while _CARD_CACHE_CLEARING:
            _CARD_RENDER_CONDITION.wait()
        _CARD_RENDER_ACTIVE += 1
    try:
        return func(*args)
    finally:
        with _CARD_RENDER_CONDITION:
            _CARD_RENDER_ACTIVE -= 1
            _CARD_RENDER_CONDITION.notify_all()


async def _render_card_in_worker(func, *args):
    return await asyncio.get_running_loop().run_in_executor(
        _CARD_RENDER_EXECUTOR, _run_card_render, func, args)


def _clear_image_asset_cache():
    """Wait for active renders, then explicitly close all cached Pillow images."""
    global _CARD_CACHE_CLEARING
    with _CARD_RENDER_CONDITION:
        _CARD_CACHE_CLEARING = True
        while _CARD_RENDER_ACTIVE:
            _CARD_RENDER_CONDITION.wait()
    try:
        with _IMG_ASSET_LOCK:
            cached = tuple(_IMG_ASSET_CACHE.values())
            _IMG_ASSET_CACHE.clear()
            for image in cached:
                try:
                    image.close()
                except Exception:
                    log.exception("Could not close a cached image asset")
    finally:
        with _CARD_RENDER_CONDITION:
            _CARD_CACHE_CLEARING = False
            _CARD_RENDER_CONDITION.notify_all()


def _get_cached_image(key: str):
    """Load bounded Pillow assets once, closing file-backed sources immediately."""
    from PIL import ImageFilter

    if key not in {"welcome_bg", "fire_strip", "cb_logo"}:
        return None
    with _IMG_ASSET_LOCK:
        if key in _IMG_ASSET_CACHE:
            return _IMG_ASSET_CACHE[key]
        if key == "welcome_bg":
            path = os.path.join(C.ASSETS_DIR, "welcome_card_bg.png")
            if os.path.isfile(path):
                image = image_resources.load_rgba_asset(path)
                runtime_cache.bounded_store(_IMG_ASSET_CACHE, key, image, max_entries=3)
                return image
        elif key == "fire_strip":
            background = _get_cached_image("welcome_bg")
            if background is not None:
                with background.convert("RGB") as rgb:
                    width, height = rgb.size
                    with rgb.crop((int(width * 0.24), int(height * 0.52),
                                   int(width * 0.71), int(height * 0.87))) as crop:
                        processed = crop.filter(ImageFilter.GaussianBlur(1.2))
                runtime_cache.bounded_store(_IMG_ASSET_CACHE, key, processed, max_entries=3)
                return processed
        elif key == "cb_logo":
            path = os.path.join(C.ASSETS_DIR, "cb_logo.png")
            if os.path.isfile(path):
                image = image_resources.load_rgba_asset(path)
                runtime_cache.bounded_store(_IMG_ASSET_CACHE, key, image, max_entries=3)
                return image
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
    """يبني خلفية نارية ويغلق الصور الوسيطة فور انتهاء استخدامها."""
    from PIL import Image, ImageDraw, ImageEnhance
    strip = _get_cached_image("fire_strip")
    if strip is not None:
        with strip.resize((W, H), Image.Resampling.LANCZOS) as resized:
            with ImageEnhance.Brightness(resized).enhance(max(0.24, 1.0 - darken)) as bright:
                contrasted = ImageEnhance.Contrast(bright).enhance(1.18)
        try:
            with Image.new("RGB", (W, H), tint) as overlay:
                base = Image.blend(contrasted, overlay, 0.18)
        finally:
            contrasted.close()
    else:
        base = Image.new("RGB", (W, H), (16, 12, 20))

    canvas = base.convert("RGBA")
    base.close()
    with Image.new("RGBA", (W, H), (0, 0, 0, 0)) as vignette:
        vd = ImageDraw.Draw(vignette)
        for y in range(H):
            alpha = int(115 * (0.35 + 0.65 * abs((y / H) - 0.5) * 2))
            vd.line([(0, y), (W, y)], fill=(8, 6, 12, alpha))
        composited = Image.alpha_composite(canvas, vignette)
    canvas.close()
    canvas = composited

    if logo_watermark:
        lg_src = _get_cached_image("cb_logo")
        if lg_src is not None:
            try:
                lh = int(H * 0.90)
                lw = int(lg_src.width * (lh / max(lg_src.height, 1)))
                with lg_src.resize((lw, lh), Image.Resampling.LANCZOS) as logo:
                    with logo.getchannel("A") as alpha:
                        with alpha.point(lambda pixel: int(pixel * 0.24)) as faded:
                            logo.putalpha(faded)
                    canvas.alpha_composite(logo, (W - lw - 16, (H - lh) // 2))
            except Exception:
                pass
    return canvas


def _render_rank_card_sync(display_name: str, av_bytes: bytes | None,
                           xp: int, level: int, rank_num: int,
                           need: int, prev: int, extras: dict | None = None,
                           fallback_name: str = "Brother"):
    """رسم كارت البروفايل بهوية CB النارية مع الحفاظ الكامل على إطارات وألوان الـ cosmetics والـ RGB."""
    import colorsys
    from PIL import ImageDraw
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
            image_resources.paste_circular_avatar(
                img, av_bytes, (acx - diam // 2, acy - diam // 2), diam)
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
    try:
        rgb = img.convert("RGB")
    finally:
        img.close()
    return rgb


async def make_rank_card(member: discord.Member, xp: int, level: int,
                         rank_num: int, need: int, prev: int, extras: dict | None = None):
    """كارت خبرة صورة بهوية CB النارية — مع إطار الزينة وشارات الخدمة والشرف."""
    av_bytes = await _fetch_avatar_safe(member, max_sec=3.5)
    return await _render_card_in_worker(
        _render_rank_card_sync, member.display_name, av_bytes,
        xp, level, rank_num, need, prev, extras, member.name)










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
            with lg_src.resize((lw, lh), Image.Resampling.LANCZOS) as logo:
                img.alpha_composite(logo, (46, 38))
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
            image_resources.paste_circular_avatar(img, av_bytes, (acx - r, acy - r), diam)
            pasted = True
        except Exception:
            pass
    if not pasted:
        d.ellipse([acx - r, acy - r, acx + r, acy + r], fill=(22, 18, 30, 255))
        if lg_src is not None:
            try:
                with lg_src.resize((156, 156), Image.Resampling.LANCZOS) as logo:
                    img.alpha_composite(logo, (acx - 78, acy - 78))
            except Exception:
                pass
    d.ellipse([acx - r - 4, acy - r - 4, acx + r + 4, acy + r + 4],
              outline=(*accent, 255), width=6)

    try:
        buf = image_resources.encode_rgb_png(img)
    finally:
        img.close()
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
            with lg_src.resize((lw, lh), Image.Resampling.LANCZOS) as logo:
                img.alpha_composite(logo, (26, (H - lh) // 2))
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
            image_resources.paste_circular_avatar(img, av_bytes, (acx - r, acy - r), diam)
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

    try:
        buf = image_resources.encode_rgb_png(img)
    finally:
        img.close()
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

async def _execute_confirmed_setup(interaction: discord.Interaction):
    """Apply the setup only after a request-bound preview and owner confirmation."""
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
           f"🔍 التدقيق النهائي: **{info.get('planned_channels', 0)}** قناة مخططة — "
           f"تصحيحات صلاحيات: **{info.get('audit_fixed', 0)}** | "
           f"قنوات خارج موضعها: **{len(info.get('audit_misplaced', []))}** | "
           f"أخطاء تدقيق: **{info.get('audit_errors', 0)}**\n"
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


async def _setup_preflight(guild: discord.Guild) -> tuple[str, str]:
    """Collect bounded read-only state for a separate, stale-checked /setup confirmation."""
    me = getattr(guild, "me", None)
    if me is None or not getattr(getattr(me, "guild_permissions", None), "administrator", False):
        raise RuntimeError("Bot administrator permission is unavailable")
    structure = preview_server_structure(guild)
    gateway = preview_gateway_permissions(guild)
    panels = await preview_tracked_panels(guild)
    states = ("different", "unchanged", "untracked", "channel_missing", "different_channel",
              "message_missing", "not_bot", "unavailable")
    panel_counts = {state: sum(result == state for _key, result in panels) for state in states}
    unresolved_panels = sum(panel_counts[state] for state in states if state not in ("different", "unchanged"))
    preview = (
        "🏗️ **معاينة /setup للقراءة فقط | Read-only preview**\n"
        f"مؤشرات الهيكل من الكاش: **{len(structure)}**؛ مؤشرات صلاحيات البوابة الجزئية: **{len(gateway)}**.\n"
        f"اللوحات المسجلة: **{panel_counts['different']}** مختلفة، **{panel_counts['unchanged']}** مطابقة، "
        f"**{unresolved_panels}** تحتاج مراجعة/غير متاحة.\n"
        "⚠️ المعاينة محدودة ولا تفحص كل الصلاحيات أو ترتيب Discord الحي؛ لا تعني أن الإصلاح آمن أو كامل."
    )
    snapshot = {
        "guild_id": guild.id,
        "structure": structure,
        "gateway": gateway,
        "panels": panels,
        "game_sections_separate": bool(C.GAME_SECTIONS_SEPARATE),
        "game_entry": C.CH_GAME_PLAY,
    }
    signature = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return preview, signature


def _setup_requester_authorized(interaction, requester_id: int, guild_id: int) -> bool:
    guild, member = getattr(interaction, "guild", None), getattr(interaction, "user", None)
    if (getattr(guild, "id", None) != guild_id
            or not isinstance(member, discord.Member)
            or getattr(member, "id", None) != requester_id
            or getattr(getattr(member, "guild", None), "id", None) != guild_id
            or getattr(member, "bot", True)):
        return False
    try:
        return staff_level(member) >= 5
    except Exception:
        log.warning("Setup confirmation authorization could not be rechecked", exc_info=True)
        return False


class SetupConfirmView(_SafeView):
    """Request-bound preview and one-shot owner confirmation for mutating /setup."""
    def __init__(self, requester_id: int, guild_id: int, expected_preview: str):
        super().__init__(timeout=120)
        self.requester_id = requester_id
        self.guild_id = guild_id
        self.expected_preview = expected_preview
        self.used = False
        self._confirmation_lock = asyncio.Lock()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not _setup_requester_authorized(interaction, self.requester_id, self.guild_id):
            await interaction.response.send_message(
                "🔒 هذا التأكيد مرتبط بالمؤسس الذي طلبه وفي السيرفر نفسه | Requester/guild mismatch.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            return False
        return await super().interaction_check(interaction)

    @discord.ui.button(label="⚠️ تأكيد إعداد السيرفر | Confirm setup", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button):
        async with self._confirmation_lock:
            if self.used or self.is_finished():
                return await interaction.response.send_message(
                    "⚠️ استُخدم التأكيد أو انتهت مهلته؛ لم نكرر الإعداد | Confirmation used/expired.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if not _setup_requester_authorized(interaction, self.requester_id, self.guild_id):
                return await interaction.response.send_message(
                    "🔒 التأكيد للمالك الأصلي فقط | Owner/requester only.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            self.used = True
            self.stop()
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not _setup_requester_authorized(interaction, self.requester_id, self.guild_id):
            return await interaction.followup.send(
                "🔒 انتهت الصلاحية؛ لم يبدأ الإعداد | Authorization revoked.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        try:
            _preview, current_signature = await _setup_preflight(interaction.guild)
        except Exception:
            log.warning("Confirmed /setup preflight is unavailable; setup blocked", exc_info=True)
            return await interaction.followup.send(
                "⚠️ تعذّرت إعادة المعاينة؛ لم نبدأ /setup. افحص الصلاحيات والحالة ثم اطلب معاينة جديدة.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if current_signature != self.expected_preview:
            return await interaction.followup.send(
                "⚠️ تغيّرت نتيجة المعاينة؛ لم نبدأ /setup. أعد المعاينة وراجع التغييرات أولًا.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if not _setup_requester_authorized(interaction, self.requester_id, self.guild_id):
            return await interaction.followup.send(
                "🔒 انتهت الصلاحية بعد المعاينة؛ لم يبدأ /setup | Authorization revoked.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await _execute_confirmed_setup(interaction)

    @discord.ui.button(label="إلغاء | Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button):
        async with self._confirmation_lock:
            if self.used or self.is_finished():
                return await interaction.response.send_message(
                    "⚠️ انتهى التأكيد أو بدأ الإعداد | Confirmation used.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if not _setup_requester_authorized(interaction, self.requester_id, self.guild_id):
                return await interaction.response.send_message(
                    "🔒 التأكيد للمالك الأصلي فقط | Owner/requester only.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            self.used = True
            self.stop()
        await interaction.response.send_message(
            "تم الإلغاء؛ لم ننفذ /setup | Cancelled; no changes.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="setup", description="معاينة ترتيب السيرفر ثم تأكيد الإعداد (للمؤسس فقط)")
@app_commands.default_permissions(administrator=True)
@need_level(5)
async def setup_cmd(interaction: discord.Interaction):
    if interaction.guild is None:
        return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        preview, signature = await _setup_preflight(interaction.guild)
    except Exception:
        log.warning("Read-only /setup preview unavailable; setup confirmation withheld", exc_info=True)
        return await interaction.followup.send(
            "⚠️ تعذّرت معاينة الهيكل والصلاحيات واللوحات؛ لم نعرض زر التنفيذ ولم نغيّر شيئًا.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    await interaction.followup.send(
        f"{preview}\n\n"
        "قد ينشئ/يعيد تسمية/يرتّب موارد ويعدّل صلاحيات، ويزامن قنوات الصنّاع أو يحدّث/ينشر أدلة البوت؛ "
        "وقد ينفذ أرشفة/تنظيفًا مفعّلًا بإعداد مستقل. لا تطبق هذه المعاينة migration. "
        "راجع الأثر ثم اضغط التأكيد؛ ستعاد المعاينة ويُرفض التنفيذ إذا تغيّرت حالتها.",
        view=SetupConfirmView(interaction.user.id, interaction.guild.id, signature),
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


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

    # 2.5) تنظيف الموارد المتقادمة المعتمدة في خطة 26 قناة:
    # - حذف قنوات الفويس الثابتة الأربعة (صوت عند الطلب بدلًا منها؛ فويس = لا سجل رسايل)
    # - حذف الرتب الملغاة: 🌐 إنجليزي + رتب الألعاب العشرة (تحت رتبة البوت فقط)
    retired_voice_names = (C.CH_VOICE_MAIN, C.CH_TEMP_VOICE, C.CH_GAME_JOIN, C.CH_ADMIN_VOICE)
    for vc in list(guild.voice_channels):
        if vc.name in retired_voice_names and vc.id != getattr(guild.afk_channel, "id", None):
            # Never disconnect members as a side effect of structural migration.
            # A cache without a usable membership snapshot is not proof of emptiness.
            members = getattr(vc, "members", None)
            if members is None or members:
                errors.append(f"لم يُحذف الفويس {vc.name}: مشغول أو حالة الأعضاء غير معروفة")
                continue
            try:
                await vc.delete(reason="/update — إلغاء الفويس الثابت (صوت عند الطلب فقط)")
                stats["cleaned_legacy"] += 1
            except Exception as ex:
                errors.append(f"حذف فويس {vc.name}: {ex}")
    retired_role_names = ["🌐 ┇ إنجليزي · 𝗘𝗻𝗴𝗹𝗶𝘀𝗁", *C.GAME_ROLE_NAMES]
    for old_role_name in retired_role_names:
        rr = get_role(guild, old_role_name)
        if rr is not None and not rr.managed and rr < me.top_role:
            try:
                await rr.delete(reason="/update — إلغاء رتبة قديمة من الخطة المعتمدة")
                stats["cleaned_legacy"] += 1
            except Exception as ex:
                errors.append(f"حذف رتبة {old_role_name}: {ex}")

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
    if pro_bot_r is not None and pro_bot_r < me.top_role and (pro_bot_r.color.value != 0xFF8C2A or pro_bot_r.hoist):
        try:
            await pro_bot_r.edit(color=discord.Color(0xFF8C2A), hoist=False,
                                 reason="/update — إخفاء رتبة البوت (hoist=False) مع الحفاظ على الموضع الهرمي تحت المؤسس")
        except Exception:
            pass

    bots_r = get_role(guild, C.BOTS_ROLE)
    if bots_r is not None and bots_r < me.top_role and (bots_r.color.value != 0x00D4FF or bots_r.hoist):
        try:
            await bots_r.edit(color=discord.Color(0x00D4FF), hoist=False,
                              reason="/update — إخفاء رتبة البوتات (hoist=False)")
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
                    await old_ch.edit(name=new_ch_nm, reason="/update — توحيد أسماء القنوات بالإنجليزية")
                    stats["topics_updated"] += 1
                except Exception as ex:
                    errors.append(f"قناة {old_ch_nm}: {ex}")
    for old_voice_nm, new_voice_nm in C.LEGACY_VOICE_RENAMES.items():
        if find_voice_channel(guild, new_voice_nm) is None:
            old_voice = find_voice_channel(guild, old_voice_nm)
            if old_voice is not None:
                try:
                    await old_voice.edit(name=new_voice_nm, reason="/update — توحيد أسماء قنوات الصوت بالإنجليزية")
                    stats["topics_updated"] += 1
                except Exception as ex:
                    errors.append(f"فويس {old_voice_nm}: {ex}")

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
    community_cat = cats.get(C.CAT_COMMUNITY)
    gam_cat = cats.get(C.CAT_GAMING)
    shop_cat = cats.get(C.CAT_SHOP)
    ops_cat = cats.get(C.CAT_OPS)

    category_ows = _setup_category_overwrites(guild)
    if community_cat is None:
        community_cat = await ensure_category(
            guild, C.CAT_COMMUNITY, category_ows[C.CAT_COMMUNITY], errors)
        cats[C.CAT_COMMUNITY] = community_cat
        if community_cat is not None and community_cat not in ordered_cats:
            # Keep every section in the configured order, including creator spaces.
            ordered_cats = []
            for category_name in C.MAIN_CATEGORIES:
                if category_name == C.CAT_STREAMS:
                    ordered_cats.extend(_streamer_categories_for_guild(guild))
                elif cats.get(category_name) is not None:
                    ordered_cats.append(cats[category_name])

    # General: كل القنوات العامة للأعضاء (الخطة المعتمدة — شات/أوامر/دعوات/تعريف/ميديا/اقتراحات)
    gen_text = []
    if gen_cat is not None:
        gen_text = [
            await ensure_text(guild, gen_cat, C.CH_CHAT, errors),
            await ensure_text(guild, gen_cat, C.CH_COMMANDS, errors),
            await ensure_text(guild, gen_cat, C.CH_INVITES, errors,
                              overwrites={**verified_ows(guild, send=False), **panel_staff_ows(guild)}),
            await ensure_text(guild, gen_cat, C.CH_INTRO, errors),
            await ensure_text(guild, gen_cat, C.CH_MEDIA, errors, overwrites=media_ows(guild)),
            await ensure_text(guild, gen_cat, C.CH_SUGGESTIONS, errors),
        ]

    community_text = []
    stats_v = next((v for v in guild.voice_channels
                    if v.name.startswith("👥・الأعضاء") or v.name == C.CH_STATS), None)
    if community_cat is not None:
        # Community: مدخلا إنشاء الروومات فقط (الألعاب + الترفيه) — الروومات الديناميكية تتولد هنا
        community_text = [
            await ensure_text(guild, community_cat, C.CH_GAME_PLAY, errors,
                              overwrites={**verified_ows(guild, send=False), **panel_staff_ows(guild)}),
            await ensure_text(guild, community_cat, C.CH_SMART_ROOM, errors,
                              overwrites={**verified_ows(guild, send=False), **panel_staff_ows(guild)}),
        ]
        # روم AFK في قسمها السفلي الخاص (CAT_AFK) — آخر قسم في السيرفر
        afk_cat = cats.get(C.CAT_AFK)
        if afk_cat is None:
            afk_cat = await ensure_category(
                guild, C.CAT_AFK, _setup_category_overwrites(guild)[C.CAT_AFK], errors)
            cats[C.CAT_AFK] = afk_cat
        if afk_cat is not None:
            await ensure_voice(
                guild, afk_cat, C.CH_AFK, errors, afk_voice_ows(guild))
        # عدّاد الأعضاء في General (الخطة المعتمدة)
        stats_ows = {**verified_ows(guild, send=False, connect=False), **panel_staff_ows(guild)}
        if gen_cat is not None:
            if stats_v is None:
                try:
                    stats_v = await guild.create_voice_channel(
                        C.CH_STATS, category=gen_cat, overwrites=stats_ows,
                        reason="/update — member-count voice channel")
                except Exception as ex:
                    errors.append(f"قناة الإحصاءات: {ex}")
            else:
                try:
                    await stats_v.edit(category=gen_cat, overwrites=stats_ows,
                                       name=C.CH_STATS,
                                       reason="/update — نقل عدّاد الأعضاء إلى General")
                except Exception as ex:
                    errors.append(f"نقل عدّاد الأعضاء: {ex}")
            if stats_v is not None:
                gen_text.append(stats_v)
                await asyncio.to_thread(cfg_update, guild.id, lambda data: data.__setitem__("stats_channel_id", stats_v.id))

    # Gaming: قنوات نصية ثابتة فقط — الروومات الديناميكية تتولد في Community
    gaming_text = []
    gaming_game_channel_groups = []
    if gam_cat is not None:
        gaming_text = [
            await ensure_text(guild, gam_cat, C.GAM_CHAT, errors),
        ]
        gaming_text.append(await ensure_text(
            guild, gam_cat, C.GAM_NEWS, errors,
            overwrites={**verified_ows(guild, send=False), **panel_staff_ows(guild)}))
        gaming_text.append(await ensure_text(
            guild, gam_cat, C.GAM_FREE_GAMES, errors,
            overwrites={**verified_ows(guild, send=False), **panel_staff_ows(guild)}))
        if C.GAME_SECTIONS_SEPARATE:
            game_categories = []
            for emoji, game_name in C.GAMES:
                game_category = await ensure_category(
                    guild, f"{emoji} {game_name}",
                    {**verified_ows(guild), **staff_ows(guild)}, errors)
                if game_category is None:
                    continue
                game_categories.append(game_category)
                game_chat = await ensure_text(guild, game_category, C.GCH_CHAT, errors)
                game_clips = await ensure_text(
                    guild, game_category, C.GCH_CLIPS, errors, overwrites=media_ows(guild))
                gaming_game_channel_groups.append([game_chat, game_clips])
            if game_categories:
                insert_at = (ordered_cats.index(gam_cat) + 1
                             if gam_cat in ordered_cats else len(ordered_cats))
                ordered_cats[insert_at:insert_at] = game_categories

    old_voice_cat = find_category(guild, C.LEGACY_VOICE_CAT_NAME)
    if old_voice_cat is not None and old_voice_cat.channels:
        errors.append(
            f"القسم الصوتي القديم ما زال يحتوي موارد محفوظة: {old_voice_cat.name}; لم نحذفها")
    if gam_cat is not None:
        try:
            await _ensure_free_games_channel(guild)
        except Exception as ex:
            errors.append(f"قناة الألعاب المجانية: {ex}")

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
            # إصلاح إنتاجي: كائنات Role وليس أرقام — create_automod_rule يقرأ .id بنفسه
            staff_role_objs = [
                role for _name, _level, role in _trusted_staff_roles(guild)
                if getattr(role, "id", None)]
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
                exempt_roles=staff_role_objs, enabled=True,
                reason="/update — AutoMod scam & external invite backstop")
    except Exception:
        pass
    # مزامنة سلّم الترقي (🎮 Gamer ← ⚡ Active ← 🔥 Veteran ← 🦁 Brotherhood ← 👑 Legend) للموثّقين الحاليين
    vr_sync = get_role(guild, C.VERIFIED_ROLE)
    if vr_sync is not None:
        xp_map = {
            int(r[0]): int(r[1])
            for r in xp_store.guild_balances(_db, guild.id)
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
        [find_text_channel(guild, n, cat=gw_cat) for n in C.CATEGORY_CHANNEL_PLAN[C.CAT_GATEWAY]] if gw_cat else [],
        [find_text_channel(guild, n, cat=news_cat) for n in C.CATEGORY_CHANNEL_PLAN[C.CAT_NEWS]] if news_cat else [],
        ([*gen_text] if gen_cat else []),
        ([*community_text] if community_cat else []),
        ([*gaming_text,
          *sorted(list(gam_cat.voice_channels), key=lambda channel: channel.position)]
         if gam_cat else []),
        *gaming_game_channel_groups,
        [find_text_channel(guild, n, cat=shop_cat) for n in C.CATEGORY_CHANNEL_PLAN[C.CAT_SHOP]] if shop_cat else [],
        ([find_text_channel(guild, n, cat=ops_cat) for n in C.CATEGORY_CHANNEL_PLAN[C.CAT_OPS]]) if ops_cat else [],
        ([find_voice_channel(guild, C.CH_AFK, cat=afk_cat)] if cats.get(C.CAT_AFK) else []),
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
                await asyncio.to_thread(cfg_update, guild.id, lambda d, s=logo_sha: d.__setitem__("logo_icon_sha", s))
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




def _get_guide_panel_specs():
    return (
        (C.CH_COMMANDS, "commands_guide", _commands_guide_embed, MemberQuickGuideView),
        (C.CH_LEVELUP, "levelup_guide", _levelup_guide_embed, LevelUpQuickView),
        (C.CH_ADMIN, "staff_ops_guide", _staff_ops_guide_embed, StaffOpsGuideView),
    )






# التحديثات القديمة التي تم تطبيقها بالفعل على السيرفر القائم قبل نظام Delta Updates (لا تتكرر أبدًا)
BASELINE_APPLIED_UPDATES: tuple[tuple[str, str], ...] = (
    ("2026_r42_security_isolation_roles", "عزل الغرباء + تحصين الصلاحيات + سلّم الرتب والدول الثنائية (PR #42)"),
)


def _get_applied_updates(guild_id: int) -> dict[str, tuple[float, str]]:
    return update_store.get_applied(_db, guild_id)


def _mark_update_applied(guild_id: int, update_id: str, summary: str = ""):
    update_store.mark_applied(_db, guild_id, update_id, summary, time.time())


def _ensure_baseline_updates(guild_id: int):
    """يسجّل التحديثات الأساسية القديمة كمطبّقة حتى لا تتكرر."""
    update_store.ensure_baseline(_db, guild_id, BASELINE_APPLIED_UPDATES,
                                 _get_applied_updates(guild_id), time.time())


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
    # [إصلاح البند 1] التعديلات تُجمع هنا وتُكتب ذريًا واحدًا في النهاية —
    # القراءة داخل المعاملة تمنع فقدان أي كتابة متزامنة (أقفال يدوية/إعدادات) بين القراءة والحفظ.
    pending: dict[str, dict] = {}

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
        pending[key] = {
            "ch": entry.get("ch", ch.id),
            "msg": entry["msg"],
            "hash": meta["fingerprint"],
            "img_sha": meta["img_sha"],
        }
        locked += 1

    if pending:
        def _apply_fingerprints(doc):
            doc.setdefault("panels", {}).update(pending)
        await asyncio.to_thread(cfg_update, guild.id, _apply_fingerprints)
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
    # [إصلاح البند 1] المراجع الناجحة تُجمع وتُكتب ذريًا واحدًا بعد الحلقة.
    cleaned_keys: list[str] = []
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
            # [إصلاح البند 1] كتابة ذرية واحدة في النهاية بدل حفظ لكل مفتاح:
            # المراجع الناجحة تُحذف جميعًا داخل معاملة واحدة بلا سباق مع كتّاب آخرين.
            cleaned_keys.append(key)
    if cleaned_keys:
        def _drop_cleaned(doc):
            doc_panels = doc.get("panels")
            if isinstance(doc_panels, dict):
                for key in cleaned_keys:
                    doc_panels.pop(key, None)
        try:
            await asyncio.to_thread(cfg_update, guild.id, _drop_cleaned)
        except Exception:
            log.exception("Could not persist cleaned guide references; stale refs clear on next run")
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

    try:
        rows = await asyncio.to_thread(invite_cleanup.candidates, C.DB_FILE, guild.id)
    except (connection.DatabaseError, OSError, ValueError, TypeError):
        return 0, ["تعذّر قراءة السجل؛ لم يُحذف شيء | Snapshot unavailable"]
    guild_channels = {getattr(channel, "id", 0): channel
                      for channel in getattr(guild, "text_channels", ())}
    hub = find_text_channel(guild, C.CH_INVITES)
    scan_channels: dict[int, object] = {hub.id: hub} if hub is not None else {}
    errors: list[str] = []
    removed = 0
    seen: set[tuple[int, int]] = {(int(cid), int(mid)) for _, mid, cid in rows if cid and mid}

    async def _delete_confirmed(message, channel_id, message_id, user_id):
        nonlocal removed
        try:
            token = await asyncio.to_thread(invite_cleanup.reserve, C.DB_FILE, guild.id, channel_id, message_id, user_id)
        except (connection.DatabaseError, OSError, ValueError, TypeError):
            errors.append(f"تعذّر حجز الرسالة {message_id} أو تحتاج مراجعة | Intent unavailable")
            return
        try:
            await message.delete()
        except Exception:
            # A failed or timed-out reply does not prove Discord did nothing.
            try:
                await asyncio.to_thread(invite_cleanup.mark_unknown, C.DB_FILE, guild.id, channel_id, message_id, token)
            except (connection.DatabaseError, OSError, ValueError, TypeError):
                log.exception("Invite deletion remains reserved for review")
            errors.append(f"نتيجة حذف الرسالة {message_id} مجهولة؛ لا إعادة تلقائية | Review required")
            return
        try:
            committed = await asyncio.to_thread(invite_cleanup.finish, C.DB_FILE, guild.id, channel_id,
                                                message_id, user_id, token)
        except (connection.DatabaseError, OSError, ValueError, TypeError):
            errors.append(f"حذف الرسالة {message_id} قد حدث؛ تعذّر تأكيد الحفظ | Review required")
            return
        if not committed:
            errors.append(f"تغيّر مرجع الرسالة {message_id} بعد الحذف؛ يحتاج مراجعة | Snapshot conflict")
            return
        removed += 1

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
            errors.append(f"مرجع بطاقة العضو {user_id} غير مكتمل؛ أُبقي للمراجعة")
            continue
        try:
            channel = await _resolve_channel(channel_id)
        except Exception:
            channel = None
        if channel is None:
            errors.append(f"قناة بطاقة العضو {user_id} غير متاحة؛ أُبقي المرجع للمراجعة")
            continue
        try:
            message = await channel.fetch_message(message_id)
        except Exception:
            errors.append(f"تعذّر التحقق من بطاقة العضو {user_id}؛ أُبقي المرجع للمراجعة")
            continue
        if (getattr(getattr(message, "author", None), "id", None) != own_id
                or getattr(message, "id", None) != message_id):
            errors.append(f"مرجع بطاقة العضو {user_id} لا يطابق رسالة البوت؛ أُبقي للمراجعة")
            continue
        await _delete_confirmed(message, channel_id, message_id, user_id)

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
            await _delete_confirmed(message, channel_id, message_id, None)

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
    """Build current local panel text without mutating stored state."""
    factories = {key: factory for _channel, key, factory, _view, _image in _get_static_panel_specs()}
    factories.update({key: factory for _channel, key, factory, _view
                      in _get_guide_panel_specs()})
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








panel_audit_cmd = _panels_subsystem.components.panel_audit_cmd
bot.tree.add_command(panel_audit_cmd)


# نشر اللوحات الجديدة: مسار الاعتماد الصريح (/panel_publish بمعاينة + تأكيد منفصل
# + حجز ledger قبل الإرسال) — مكتب بالاختبارات التكاملية (test_panel_publication_integration
# / test_panel_publish_store) واعتُمد للتشغيل الفعلي؛ إعدامه كان يترك السيرفر الجديد
# بدون لوحات نهائيًا بعد /wipe + /setup.
_PANEL_NEW_PUBLICATION_ENABLED = True
# Stable footer markers identify newer panels; older panels use conservative heuristics.
_PANEL_ROLE_KEYS = ("roles_countries", "roles_ranks", "roles_alerts")

















panel_recover_cmd = _panels_subsystem.components.panel_recover_cmd
bot.tree.add_command(panel_recover_cmd)

content_settings_cmd = _content_subsystem.components.content_settings_cmd
bot.tree.add_command(content_settings_cmd)


content_game_cmd = _content_subsystem.components.content_game_cmd
bot.tree.add_command(content_game_cmd)


content_games_cmd = _content_subsystem.components.content_games_cmd
bot.tree.add_command(content_games_cmd)


content_interest_cmd = _content_subsystem.components.content_interest_cmd
bot.tree.add_command(content_interest_cmd)


content_preview_cmd = _content_subsystem.components.content_preview_cmd
bot.tree.add_command(content_preview_cmd)


news_preview_cmd = _content_subsystem.components.news_preview_cmd
bot.tree.add_command(news_preview_cmd)


content_audit_cmd = _content_subsystem.components.content_audit_cmd
bot.tree.add_command(content_audit_cmd)









panel_publish_cmd = _panels_subsystem.components.panel_publish_cmd
bot.tree.add_command(panel_publish_cmd)







update_cmd = _admin_subsystem.components.update_cmd
bot.tree.add_command(update_cmd)
operations_summary_cmd = _admin_subsystem.components.operations_summary_cmd
bot.tree.add_command(operations_summary_cmd)
control_cmd = _admin_subsystem.components.control_cmd
bot.tree.add_command(control_cmd)



# ══════════════════════ التحديث الذاتي المباشر من GitHub (حتى لو Private) ══════════════════════
_RESTART_AFTER_CLOSE = False
_UPDATER_LOCK = asyncio.Lock()
_LAST_UPDATE_ETAG = None
_UPDATER_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   ".last_commit_sha")
_UPDATER_ALLOWED_FILES = {"main.py", "bot.py", "config.py", "requirements.txt"}
# M-fix (S1): نطاق التحديث مُشتق من الهيكل الفعلي للريبو — كل وحدات الكود الجذرية
# + حزم cogs/ و db/ + ملفات migrations/ التشغيلية. القائمة القديمة (4 ملفات فقط)
# كانت تخلي omitted_modules دائمًا True → أي تحديث يُلغى، وملفات _CORE
# (settings.py، bidi_utils.py، cogs/social.py) ما كانتش هتتحدث أبدًا.
_UPDATER_CODE_DIRS = ("cogs/", "db/", "migrations/")
# M-fix (S2): سقف حجم blob الواحد — أكبر أصل حاليًا ≈ 3MB؛ الـ 16MB يمنع أي
# تضخّم غير متوقع للذاكرة من ريبو مخترق/تالف دون إبطال الأصول الحقيقية.
_UPDATER_MAX_BLOB_BYTES = 16 * 1024 * 1024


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
    # وحدات الكود الجذرية (settings.py، safe_source_fetch.py، … كل الملفات الجذرية)
    if rel_path.endswith(".py") and "/" not in rel_path:
        return True
    # حزم الكود المعروفة وملفات الـ migrations التشغيلية
    if rel_path.startswith(_UPDATER_CODE_DIRS) and not rel_path.endswith("/"):
        if rel_path.endswith(".py") or rel_path.endswith(".sql"):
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
                        declared = bresp.content_length
                        if declared is not None and declared > _UPDATER_MAX_BLOB_BYTES:
                            _LAST_UPDATE_ETAG = None
                            return False, (f"حجم `{rel}` ({declared // (1024 * 1024)}MB) "
                                           f"يتجاوز سقف التحديث — تم الإلغاء بأمان.")
                        raw = await bresp.read()
                    if len(raw) > _UPDATER_MAX_BLOB_BYTES:
                        _LAST_UPDATE_ETAG = None
                        return False, f"حجم `{rel}` يتجاوز سقف التحديث — تم الإلغاء بأمان."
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
                    await asyncio.to_thread(_clear_image_asset_cache)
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
            _recovery_close_task = asyncio.create_task(bot.close())
            # M-fix: استرجاع استثناء المهمة عشان ما يظهرش "Task exception was never retrieved"
            _recovery_close_task.add_done_callback(
                lambda t: t.exception() and log.exception("إيقاف للاستعادة فشل",
                                                           exc_info=t.exception()))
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
        _restart_task = asyncio.create_task(_trigger_clean_restart(summary))
        # M-fix: استرجاع استثناء المهمة بدل ما يضيع كـ "Task exception was never retrieved"
        _restart_task.add_done_callback(
            lambda t: t.exception() and log.exception("إعادة التشغيل النظيفة فشلت",
                                                       exc_info=t.exception()))
    else:
        await interaction.followup.send(f"ℹ️ {summary}", ephemeral=True)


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
    try:
        if publish:
            target_ch = find_text_channel(interaction.guild, C.CH_ANNOUNCE) or find_text_channel(interaction.guild, C.CH_LEVELUP)
            if target_ch is None:
                return await interaction.followup.send("❌ روم الإعلانات غير موجود.", ephemeral=True)
            file = discord.File(card, "mvp_card.png")
            try:
                await target_ch.send(
                    embed=emb, file=file,
                    allowed_mentions=discord.AllowedMentions.none())
            finally:
                file.close()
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
        file = discord.File(card, "mvp_card.png")
        try:
            return await interaction.followup.send(
                embed=emb, file=file, ephemeral=True)
        finally:
            file.close()
    finally:
        card.close()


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

    n_tables = maintenance.table_count(_db)
    ping_ms = round(bot.latency * 1000)

    all_tasks = [
        ("Lockdown", lockdown_watchdog),
        ("TempVoice", temp_voice_cleanup),
        ("SmartRooms", smart_room_cleanup),
        ("GameRooms", game_room_cleanup),
        ("GuardedCleanup", _rooms_subsystem.components.guarded_room_cleanup),
        ("VoiceXP", voice_xp_task),
        ("AutoUpdate", auto_update_task),
        ("Streams", stream_watch_task),
        ("Stats", stats_task),
        ("AutoSlow", auto_slow_task),
        ("PurgeExpired", purge_expired_task),
        ("MVP", mvp_spotlight_task),
        ("Janitor", memory_janitor_task),
        ("Presence", presence_rotator_task),
        ("Sessions", F.session_scheduler_task),
    ]
    disabled = set()
    if not _AUTO_UPDATER_ENABLED or not C.AUTO_UPDATE_TOKEN or not C.AUTO_UPDATE_REPO:
        disabled.add("AutoUpdate")
    if not C.PURGE_EXPIRED_ENABLED:
        disabled.add("PurgeExpired")
    if not _AUTO_ROOM_CLEANUP_ENABLED:
        disabled.update(("TempVoice", "SmartRooms", "GameRooms"))
    if not (C.GAME_ROOM_CLEANUP_ENABLED and _GAME_ROOM_RESERVATIONS_ENABLED):
        disabled.add("GuardedCleanup")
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
    cleanup_status = room_cleanup_status()
    e.add_field(
        name="🎮 Game-room cleanup",
        value=(
            f"GameRooms: {'running' if cleanup_status['fast_running'] else 'stopped'} "
            f"(configured={cleanup_status['fast_enabled']}); empty={cleanup_status['empty_grace_seconds']}s; "
            f"never-joined={cleanup_status['never_joined_seconds']}s.\n"
            f"GuardedCleanup: {'running' if cleanup_status['guarded_running'] else 'stopped'} "
            f"(configured={cleanup_status['guarded_enabled']}); grace={cleanup_status['guarded_grace_seconds']}s. "
            "Current-process status only; a pending delete keeps its owner lock."
        ),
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


fixperms_cmd = _moderation_subsystem.components.fixperms_cmd
bot.tree.add_command(fixperms_cmd)


raidmode_cmd = _moderation_subsystem.components.raidmode_cmd
bot.tree.add_command(raidmode_cmd)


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


wipe_cmd = _admin_subsystem.components.wipe_cmd
bot.tree.add_command(wipe_cmd)






# ── الإشراف ──
warn_cmd = _moderation_subsystem.components.warn_cmd
bot.tree.add_command(warn_cmd)


warnings_cmd = _moderation_subsystem.components.warnings_cmd
bot.tree.add_command(warnings_cmd)


clearwarn_cmd = _moderation_subsystem.components.clearwarn_cmd
bot.tree.add_command(clearwarn_cmd)


mute_cmd = _moderation_subsystem.components.mute_cmd
bot.tree.add_command(mute_cmd)


unmute_cmd = _moderation_subsystem.components.unmute_cmd
bot.tree.add_command(unmute_cmd)


kick_cmd = _moderation_subsystem.components.kick_cmd
bot.tree.add_command(kick_cmd)


ban_cmd = _moderation_subsystem.components.ban_cmd
bot.tree.add_command(ban_cmd)


clear_cmd = _moderation_subsystem.components.clear_cmd
bot.tree.add_command(clear_cmd)


lock_cmd = _moderation_subsystem.components.lock_cmd
bot.tree.add_command(lock_cmd)


unlock_cmd = _moderation_subsystem.components.unlock_cmd
bot.tree.add_command(unlock_cmd)


slowmode_cmd = _moderation_subsystem.components.slowmode_cmd
bot.tree.add_command(slowmode_cmd)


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
    streamers = streamer_hubs.creator_ids(_db, interaction.guild_id)
    if not streamers:
        return await interaction.response.send_message(
            "لا يوجد صنّاع محتوى معتمدون بعد.", ephemeral=True,
        )
    lines = []
    for (user_id,) in streamers:
        channels = streamer_hubs.creator_channels(_db, interaction.guild_id, user_id, active_only=True)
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


# ── المستويات: subsystem logic lives in cogs/profile_leaderboard.py ──
_profile_subsystem = ProfileLeaderboard(
    db=lambda: _db, level_of=level_of, next_level_xp=next_level_xp,
    staff_level=staff_level, make_rank_card=make_rank_card,
    get_top_wingman=lambda *args: F.get_top_wingman(*args),
    profile_extras=lambda *args: F.get_user_profile_extras(*args))
_build_leaderboard_embed = _profile_subsystem.build_leaderboard
LeaderboardView = make_leaderboard_view(_SafeView, _build_leaderboard_embed)


@bot.tree.command(name="about", description="ℹ️ تعرّف على Sam Official وميزات البوت")
async def about_cmd(interaction: discord.Interaction):
    """Public bot information; available in DMs and before server verification."""
    embed = discord.Embed(
        title=f"ℹ️ عن {C.SERVER_NAME}",
        description=(
            "Sam Official رفيق مجتمع الألعاب في Clan of Brothers.\n"
            "يوفّر أدوات للغرف الذكية، التفاعل، المستويات والفعاليات، بالعربية والإنجليزية.\n\n"
            "اكتب `/help` لمعرفة الأوامر المتاحة لك؛ لا تمنح هذه الصفحة صلاحيات إدارية."
        ),
        color=0xF1C40F,
        timestamp=discord.utils.utcnow(),
    )
    embed.add_field(
        name="🎮 المجتمع",
        value="غرف لعب وصوت، مستويات ومهام، دعوات وأنشطة مجتمعية.",
        inline=False,
    )
    embed.add_field(
        name="🛡️ الاستخدام الآمن",
        value="الأوامر الحساسة تبقى مقيّدة حسب الرتبة؛ استخدم `/help` لمراجعة المتاح لك.",
        inline=False,
    )
    embed.set_footer(text=C.append_creator_signature())
    C.bidi_fix_embed(embed)
    await interaction.response.send_message(
        embed=embed,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="profile", description="عرض بطاقة الخبرة والبيانات الشخصية لك وحدك")
@app_commands.guild_only()
async def profile_cmd(interaction: discord.Interaction):
    return await _profile_subsystem.profile(interaction)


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
    return await _profile_subsystem.leaderboard(interaction, period, LeaderboardView)



# ══════════════════════ كشف البث التلقائي (مجّاني) ══════════════════════
_HTTP_UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/124.0 Safari/537.36")}
STREAM_DUE = {}        # (gid, uid, platform) -> موعد الفحص الجاي
STREAM_FAILS = {}      # (gid, uid, platform) -> عدد الفشل المتتالي
_LIVE_IN_FLIGHT = set()  # منع الإعلان المزدوج لنفس الستريمر
_TWT_WEB_CID = "kimne78kx3ncx6brgo4mv6wki5h1ko"  # client-id العام بتاع موقع تويتش (مش سر)


_MAX_HTTP_BYTES = 512 * 1024  # حد أقصى 512KB لكل استجابة HTTP لمنع استنزاف الذاكرة






_HANDLE_SAFE_RX = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")




_YT_ID_CACHE = {}


































_STREAM_PLATFORM_IN_FLIGHT: set[tuple[int, int, str]] = set()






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
        return streamer_store.is_registered(_db, member.guild.id, member.id)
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
    if lvl == 1 and not is_st:
        verified = (isinstance(member, discord.Member) and member.guild is not None
                    and (role := get_role(member.guild, C.VERIFIED_ROLE)) is not None
                    and role in member.roles)
        if not verified:
            return [("start", "🌱 ابدأ هنا | Get started", [
                ("القوانين | Rules", "اقرأ القوانين أولًا | Read the rules first."),
                ("التفعيل | Verify", "افتح قناة التفعيل واتبع خطوات اللوحة | Follow the verification panel."),
                ("الدعم | Support", "لو احتجت مساعدة تواصل مع فريق الدعم | Ask staff for help."),
            ])]
    out = []
    for key, title, items in C.HELP_SECTIONS:
        if key == "streamer":
            if is_st or lvl >= 4:
                out.append((str(key), title, items))
        elif isinstance(key, int) and lvl >= key:
            out.append((str(key), title, items))
    return out


def _build_quick_level_embed(guild: discord.Guild, member: discord.Member, *, summary=None) -> discord.Embed:
    """يبني بطاقة مستواي السريعة (Ephemeral) لكل شخص لوحده — صفر سبام في الشات."""
    gid, uid = guild.id, member.id
    if summary is None:
        summary = profile_summary.quick_level(C.DB_FILE, gid, uid)
    xp, rank_num, streak = summary
    lvl = level_of(xp)
    prev_xp = C.LEVEL_XP_FACTOR * lvl * lvl
    need_xp = next_level_xp(lvl)
    span = max(1, need_xp - prev_xp)
    cur_in = max(0, xp - prev_xp)
    pct = min(100, int((cur_in / span) * 100))
    filled = round(pct / 10)
    bar = "🟧" * filled + "⬛" * (10 - filled)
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
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        summary = await asyncio.to_thread(profile_summary.quick_level, C.DB_FILE,
                                          interaction.guild.id, interaction.user.id)
        emb = _build_quick_level_embed(interaction.guild, interaction.user, summary=summary)
    except (connection.DatabaseError, OSError, ValueError, TypeError):
        log.exception("Quick level snapshot unavailable")
        return await interaction.followup.send("⚠️ تعذّر عرض المستوى الآن | Level unavailable.", ephemeral=True,
                                               allowed_mentions=discord.AllowedMentions.none())
    await interaction.followup.send(embed=emb, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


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
        "-# ✦ دليل مختصر حسب رتبتك؛ بعض الأوامر لها شروط أو صلاحيات إضافية."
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
    e.set_footer(text="التحقق النهائي من الصلاحيات عند التنفيذ • ظاهر لك فقط (Ephemeral)")
    return C.bidi_fix_embed(e)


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

        if sections and sections[0][0] == "start":
            return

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


















help_cmd = _community_subsystem.components.help_cmd
bot.tree.add_command(help_cmd)


# ══════════════════════ فلاتر الرسايل + التحويلات ══════════════════════
MEDIA_RX = re.compile(r"https?://[^\s<>()]+", re.I)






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
                    await asyncio.to_thread(cfg_update, guild.id,
                               lambda d, _cid=ch.id: d.__setitem__("stats_channel_id", _cid))
            if ch is None:
                continue
            online = sum(1 for m in guild.members
                         if not m.bot and str(m.status) != "offline")
            # اسم ثنائي اللغة (عربي | إنجليزي) — البادئة "👥・الأعضاء" ثابتة
            # لتعمل المطابقة الاحتياطية بالبادئة في setup وstats_task.
            name = (f"👥・الأعضاء: {guild.member_count} ┇ متصلين: {online}"
                    f"｜Members: {guild.member_count} ┇ Online: {online}")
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
    runtime_cache.bounded_append(
        AUTO_SLOW_BUF, message.channel.id, now, max_entries=512, max_values=150)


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






























invites_cmd = _community_subsystem.components.invites_cmd
bot.tree.add_command(invites_cmd)


# ══════════════════════ تتبع الدعوات ══════════════════════


on_invite_create = _community_subsystem.components.on_invite_create
bot.event(on_invite_create)


on_invite_delete = _community_subsystem.components.on_invite_delete
bot.event(on_invite_delete)




# ══════════════════════ صيانة SQLite والنسخ كمهام مستقلة ══════════════════════
@tasks.loop(hours=24)
async def purge_expired_task():
    """Delete expired rows only when the independent maintenance flag is enabled."""
    if not C.PURGE_EXPIRED_ENABLED:
        return
    cutoff_day = (C.now_cairo() - timedelta(days=30)).strftime("%Y-%m-%d")
    try:
        await asyncio.to_thread(maintenance.purge_expired, C.DB_FILE, cutoff_day)
        log.info("Expired SQLite maintenance completed")
    except Exception:
        log.exception("Expired SQLite maintenance failed")


@purge_expired_task.before_loop
async def _before_purge_expired():
    await bot.wait_until_ready()


# ══════════════════════ نجم الأسبوع / الشهر (MVP Card — هادئ بدون منشن جماعي) ══════════════════════
def _resolve_mvp_winner(guild: discord.Guild, period_kind: str, period_key: str) -> tuple[discord.Member | None, int]:
    """يرجع أعلى عضو (غير بوت) في الأسبوع أو الشهر المطلوب مع نقاطه."""
    rows = mvp_runs.candidates(_db, guild.id, period_kind, period_key,
                               lambda: C.now_cairo().strftime("%Y-%m"))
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
    return mvp_runs.load(_db, guild_id, period_kind, period_key)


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
    return mvp_runs.create(C.DB_FILE, guild.id, period_kind, period_key,
                           winner.id, int(points), int(channel.id), now_ts)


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
            await asyncio.to_thread(cfg_update, guild.id, lambda data: data.__setitem__(cfg_field, period_key))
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
                bound = await asyncio.to_thread(
                    mvp_transitions.bind_channel, C.DB_FILE, guild.id, period_kind, period_key,
                    int(current_channel_id), now_ts)
                if not bound:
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
            resolved = await asyncio.to_thread(
                mvp_transitions.clear_channel_resolution, C.DB_FILE, guild.id, period_kind,
                period_key, stored_channel_id, time.time())
            if not resolved:
                return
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
            reconciled = await asyncio.to_thread(
                mvp_transitions.reconcile_sent, C.DB_FILE, guild.id, period_kind, period_key,
                message_id, send_attempted_at, lease_until, time.time())
            if not reconciled:
                return
            status = "sent"
        else:
            log.error("MVP manual reconciliation required: expired attempt not found in bounded history "
                      "guild=%s marker=%s; refusing resend", guild.id, marker)
            return

    if status == "pending":
        # A legacy reopened attempt may already have reached Discord.
        if send_attempted_at is not None:
            log.error("MVP manual reconciliation required: pending run has an earlier attempt "
                      "guild=%s marker=%s; refusing resend", guild.id, marker)
            return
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
                recovered = await asyncio.to_thread(
                    mvp_transitions.recover_legacy, C.DB_FILE, guild.id, period_kind, period_key,
                    message_id, time.time())
                if not recovered:
                    return
                if get_cfg(guild.id).get(cfg_field) != period_key:
                    await asyncio.to_thread(cfg_update, guild.id, lambda data: data.__setitem__(cfg_field, period_key))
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
        try:
            # Claim only immediately before the remote side effect: rendering cannot expire a lease.
            now_ts = time.time()
            claimed = await asyncio.to_thread(
                mvp_transitions.claim_send, C.DB_FILE, guild.id, period_kind, period_key,
                now_ts, now_ts + _MVP_SEND_LEASE_SECONDS)
            if not claimed:
                return
            send_attempted_at = now_ts
            file = discord.File(card, "mvp_card.png")
            try:
                sent_message = await channel.send(
                    embed=embed, file=file,
                    allowed_mentions=discord.AllowedMentions.none())
            except Exception:
                # The remote send may have succeeded; leave the lease for history reconciliation.
                log.exception("MVP announcement send outcome is uncertain guild=%s marker=%s",
                              guild.id, marker)
                return
            finally:
                file.close()
            message_id = getattr(sent_message, "id", None)
            finalized_send = await asyncio.to_thread(
                mvp_transitions.finalize_send, C.DB_FILE, guild.id, period_kind, period_key,
                message_id, send_attempted_at, time.time())
            if not finalized_send:
                log.warning("MVP send completed after its lease was superseded guild=%s marker=%s",
                            guild.id, marker)
                return
            status = "sent"
        finally:
            card.close()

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
    completed = await asyncio.to_thread(
        mvp_transitions.mark_done, C.DB_FILE, guild.id, period_kind, period_key, time.time())
    if not completed:
        return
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
        await asyncio.to_thread(cfg_update, guild.id, lambda data: data.__setitem__(cfg_field, period_key))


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
            for kind, key in mvp_runs.unfinished(_db, guild.id)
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
    for cache, ttl, limit in (
        (XP_COOLDOWN, max(CHAT_XP_COOLDOWN * 4, 300), 4096),
        (VOICE_XP, 3600, 2048),
        (SR_COOLDOWN, max(C.SMART_COOLDOWN * 4, 600), 2048),
        (SR_CARD_DEBOUNCE, 600, 512),
        (TEMP_VOICE_COOLDOWN, 300, 2048),
        (_GR_COOLDOWN, max(C.GAME_ROOM_COOLDOWN * 4, 300), 2048),
        (_last_presence_announce, 3600, 512),
        (_GR_BTN_CD, 120, 2048),
        (_INV_BTN_CD, 120, 512),
        (_GR_KNOCK_CD, max(C.GAME_ROOM_KNOCK_COOLDOWN * 4, 300), 1024),
        (_GR_CALL_CD, max(C.GAME_ROOM_CALL_COOLDOWN * 2, 600), 1024),
    ):
        stale = [k for k, ts in list(cache.items()) if now - ts > ttl]
        for k in stale:
            cache.pop(k, None)
            removed += 1
        removed += runtime_cache.trim_oldest(cache, limit)
    # B4: تنظيف طلبات الانضمام المعلقة في Smart-Rooms الأقدم من ساعة
    for k, val in list(SR_PENDING.items()):
        ts_p = float(val) if type(val) in (int, float) else 0.0
        if ts_p and now - ts_p > 3600:
            SR_PENDING.pop(k, None)
            removed += 1
    removed += runtime_cache.trim_oldest(SR_PENDING, 512)
    # B4: تنظيف كاشات الستريمرز غير النشطين في قاعدة البيانات
    active_st = set(streamer_hubs.all_creators(_db))
    for sd in (STREAM_DUE, STREAM_FAILS):
        for k in list(sd.keys()):
            if (k[0], k[1]) not in active_st:
                sd.pop(k, None)
                removed += 1
        removed += runtime_cache.trim_oldest(sd, 1024)
    # SPAM_BUF / SPAM_MARKS / NUKE_AUDIT (guild -> user -> ...)
    for gid, users in list(SPAM_BUF.items()):
        for uid, lst in list(users.items()):
            lst[:] = [x for x in lst if now - x[0] < C.SPAM_RATE_WINDOW * 2]
            if not lst:
                users.pop(uid, None)
                removed += 1
        if not users:
            SPAM_BUF.pop(gid, None)
    removed += runtime_cache.trim_nested_oldest(SPAM_BUF, 4096)
    for gid, users in list(_CROSS_CH_SPAM.items()):
        for uid, lst in list(users.items()):
            lst[:] = [x for x in lst if now - x[0] < C.CROSS_CH_SPAM_WINDOW * 2]
            if not lst:
                users.pop(uid, None)
                removed += 1
        if not users:
            _CROSS_CH_SPAM.pop(gid, None)
    removed += runtime_cache.trim_nested_oldest(_CROSS_CH_SPAM, 4096)
    for gid, marks in list(SPAM_MARKS.items()):
        for uid, ts in list(marks.items()):
            if now - ts > C.SPAM_REPEAT_HOURS * 3600:
                marks.pop(uid, None)
                removed += 1
        if not marks:
            SPAM_MARKS.pop(gid, None)
    removed += runtime_cache.trim_nested_oldest(SPAM_MARKS, 8192)
    for gid, users in list(NUKE_AUDIT.items()):
        for uid, lst in list(users.items()):
            lst[:] = [t for t in lst if now - t <= C.ANTINUKE_WINDOW * 2]
            if not lst:
                users.pop(uid, None)
                removed += 1
        if not users:
            NUKE_AUDIT.pop(gid, None)
    removed += runtime_cache.trim_nested_oldest(NUKE_AUDIT, 4096)
    for gid, lst in list(RAID_BUF.items()):
        lst[:] = [(t, m) for t, m in lst if now - t <= C.JOIN_RAID_WINDOW * 2]
        if not lst:
            RAID_BUF.pop(gid, None)
            removed += 1
    removed += runtime_cache.trim_oldest(RAID_BUF, 64)
    # L13-fix: إسنادات الدعوات المتزامنة (نافذة 5 ثوانٍ) — أي سجل أقدم من دقيقة مهمل،
    # والقوائم الفاضية تُحذف كي لا تبقى لكل سيرفر قائمة خالصة للابد.
    for gid, lst in list(_recent_invite_attributions.items()):
        fresh = [entry for entry in lst if now - entry[0] <= 60]
        removed += len(lst) - len(fresh)
        if fresh:
            lst[:] = fresh
        else:
            _recent_invite_attributions.pop(gid, None)
    for gid, lst in list(LOCKDOWN_ATTACKERS.items()):
        lst[:] = [(t, u) for t, u in lst if now - t <= C.MASS_SPAM_WINDOW * 2]
        if not lst:
            LOCKDOWN_ATTACKERS.pop(gid, None)
            removed += 1
    removed += runtime_cache.trim_oldest(LOCKDOWN_ATTACKERS, 64)
    for cid, lst in list(AUTO_SLOW_BUF.items()):
        lst[:] = [t for t in lst if now - t <= 120]
        if not lst:
            AUTO_SLOW_BUF.pop(cid, None)
            removed += 1
    removed += runtime_cache.trim_oldest(AUTO_SLOW_BUF, 512)
    removed += runtime_cache.trim_oldest(_YT_ID_CACHE, 500)
    # تصفية SR_JOINED و SR_OWNER_GONE مقابل الغرف النشطة فعليًا
    active_cats = maintenance.smart_room_categories(_db)
    for s in (SR_JOINED, SR_OWNER_GONE):
        dead = s - active_cats
        if dead:
            s.difference_update(dead)
            removed += len(dead)
    # تنظيف كاشات روومات الألعاب الذكية الخاصة بالقنوات النشطة فقط.
    active_gr = maintenance.game_room_channels(_db)
    for cid in [c for c in list(_GR_JOIN_ORDER) if c not in active_gr]:
        _GR_JOIN_ORDER.pop(cid, None)
        removed += 1
    for members in _GR_JOIN_ORDER.values():
        removed += runtime_cache.trim_oldest(members, 64)
    removed += runtime_cache.trim_nested_oldest(_GR_JOIN_ORDER, 4096)
    removed += runtime_cache.trim_oldest(_GR_JOIN_ORDER, 512)
    for cid, lst in list(_GR_RENAME_TS.items()):
        lst[:] = [t for t in lst if now - t < C.GAME_ROOM_RENAME_WINDOW]
        if not lst or cid not in active_gr:
            _GR_RENAME_TS.pop(cid, None)
            removed += 1
    removed += runtime_cache.trim_oldest(_GR_RENAME_TS, 512)
    # B4: تنظيف كاشات Social المؤقتة أيضًا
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
    # حماية: فشل تتبع الدعوات/تسجيل العودة ما يمنعش الترحيب والسجل لأي عضو.
    try:
        await _track_invite(member)
    except Exception:  # noqa: BLE001 — خطأ DB/API في التتبع ما يوقفش بقية التدفق
        log.exception("تعذّر تتبع دعوة العضو %s في السيرفر %s", member.id, member.guild.id)

    # سجل العودة والحسابات العريقة (ميزة #2)
    try:
        returning = await asyncio.to_thread(member_history.record_join, C.DB_FILE,
                                            member.guild.id, member.id, time.time())
    except Exception:  # noqa: BLE001 — نتكمل كأنه عضو جديد عادي
        log.exception("تعذّر تسجيل دخول العضو %s في السيرفر %s", member.id, member.guild.id)
        returning = False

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
        wbuf = None
        welcome_file = None
        welcome_asset = None
        try:
            wbuf = await make_welcome_card(
                member, inviter_name=None, returning=returning, theme="normal")
            if wbuf is not None:
                e.set_image(url="attachment://welcome_card.png")
                welcome_file = discord.File(wbuf, "welcome_card.png")
                await ch.send(content=member.mention, embed=e,
                              file=welcome_file, view=w_view,
                              allowed_mentions=discord.AllowedMentions(users=True))
            else:
                welcome_asset = _attach_image(e, "welcome")
                if welcome_asset:
                    await ch.send(content=member.mention, embed=e,
                                  file=welcome_asset, view=w_view,
                                  allowed_mentions=discord.AllowedMentions(users=True))
                else:
                    await ch.send(content=member.mention, embed=e, view=w_view,
                                  allowed_mentions=discord.AllowedMentions(users=True))
        except Exception:
            pass
        finally:
            if welcome_file is not None:
                welcome_file.close()
            if welcome_asset is not None:
                welcome_asset.close()
            if wbuf is not None:
                wbuf.close()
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
            await asyncio.to_thread(member_history.record_departure, C.DB_FILE, member.guild.id, member.id,
                                    member.joined_at.timestamp() if member.joined_at else now, now)
        except Exception:
            log.exception("Member departure accounting failed")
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
        # إصلاح L32: أخطاء دورة الحضور/البث إلى الـ logger بدل الطباعة على الكونسول.
        log.warning("[game-room-presence] presence cycle failed: %s", ex)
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
    try:
        state_live, _state_auto, _until, _last_video = _streamer_platform_state(
            after.guild.id, after.id, platform,
        )
    except Exception:  # noqa: BLE001 — فشل قراءة الحالة: نتخطى الإعلان بدون أعطال متتالية
        log.exception("تعذّرت قراءة حالة البث للحضور — إعلان %s/%s متخطى",
                      after.guild.id, after.id)
        return
    if state_live:
        return
    key = (after.guild.id, after.id, platform)
    last = _last_presence_announce.get(key, 0)
    if time.time() - last < 300 or key in _STREAM_PLATFORM_IN_FLIGHT:
        return
    runtime_cache.bounded_store(_last_presence_announce, key, time.time(), max_entries=512)
    if not runtime_cache.bounded_add(_STREAM_PLATFORM_IN_FLIGHT, key, max_entries=4096):
        return
    try:
        probe = {
            "live": True,
            "title": (activity.name or "بث مباشر")[:200],
            "url": _safe_live_url(platform, url),
        }
        snapshot = await asyncio.to_thread(streamer_presence.snapshot, C.DB_FILE,
                                           after.guild.id, after.id, platform)
        if snapshot is None or snapshot[1][0] != channel_id:
            log.warning("Streamer presence state changed; announcement skipped")
            return
        ok = await _post_live(after.guild, after.id, snapshot[0][0], platform, probe)
        if ok:
            recorded = await asyncio.to_thread(streamer_presence.record_sent, C.DB_FILE, after.guild.id,
                                               after.id, platform, snapshot, time.time() + 12 * 3600,
                                               tuple(C.PLATFORM_META))
            if not recorded:
                log.warning("Streamer presence state changed after announcement; manual review required")
    finally:
        _STREAM_PLATFORM_IN_FLIGHT.discard(key)


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    author = getattr(after, "author", None) or getattr(before, "author", None)
    if author is None or author.bot or after.guild is None \
            or before.content == after.content:
        return
    if getattr(after.channel, "name", "") == C.CH_TRAP:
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
    # إصلاح M10: مقارنة قناة المصيدة بالتطبيع القياسي بدل الاسم الحرفي —
    # قناة معاد تسميتها (بنفس الاسم بخط مضلّع/مسافات) كانت تتجاوز الفلتر.
    if C.normalize_discord_name(getattr(message.channel, "name", "")) == C.normalize_discord_name(C.CH_TRAP):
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
    _rooms_subsystem.components.invalidate_cleanup_voice_observations(before, after)
    # إنشاء الفويس المؤقت السريع (ادخل الروم → اتولد لك فويس)
    if after.channel and before.channel != after.channel:
        # إصلاح L33: البوابات بالمعرّفات المسجّلة في guild_cfg بدل الاسم الحرفي —
        # إعادة تسمية القناة ما تعطلش الميزة؛ المعرف يتعلّم من أول استخدام بالاسم.
        # إصلاح إنتاجي: VoiceState لا يملك .guild — المصدر الصحيح هو member.guild
        # (كان يفشل بـ AttributeError على كل حدث فويس ويغرق الكونسول).
        # حماية: إعداد تالف أو DB مشغول ما يوقفش ميزات الفويس كلها — البوابات تبقى غير معروفة.
        _tv_gate = None
        _gj_gate = None
        try:
            _gid_cfg = get_cfg(member.guild.id)
            _tv_gate = _gid_cfg.get("temp_voice_join_channel_id")
            _gj_gate = _gid_cfg.get("game_join_channel_id")
            if _tv_gate is None and getattr(after.channel, "name", "") == C.CH_TEMP_VOICE:
                _new_id = after.channel.id
                # cfg_update = BEGIN IMMEDIATE — ننقلها عن الـ event loop (فاي 15ث تحت الضغط)
                await asyncio.to_thread(
                    cfg_update, member.guild.id,
                    lambda d, _id=_new_id: d.setdefault("temp_voice_join_channel_id", _id))
                _tv_gate = _new_id
            if _gj_gate is None and getattr(after.channel, "name", "") == C.CH_GAME_JOIN:
                _new_id = after.channel.id
                await asyncio.to_thread(
                    cfg_update, member.guild.id,
                    lambda d, _id=_new_id: d.setdefault("game_join_channel_id", _id))
                _gj_gate = _new_id
        except Exception:  # noqa: BLE001 — تعلّم البوابة فشل، نكمل بالبوابات المعروفة
            log.exception("[voice-gate] تعذّر تعلّم بوابة الفويس في السيرفر %s", member.guild.id)
        if after.channel.id == _tv_gate:
            await handle_temp_voice_join(member, after.channel)
        elif after.channel.id == _gj_gate:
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
        log.warning("[game-room] %s", ex)
    # الروومات الذكية: كارت حي + ذروة + إشعار استلام + حذف تلقائي عند الفراغ
    try:
        await smart_voice_track(member, before, after)
    except Exception as ex:
        log.warning("[smart-room] %s", ex)
    # نقاط الفويس بتتحسب في المهمة الدورية (voice_xp_task)


@bot.event
async def on_command_error(ctx, error):
    """تجاهل CommandNotFound الصامت حتى لا يمتلئ السجل بأخطاء رسائل تبدأ بـ !."""
    if isinstance(error, commands.CommandNotFound):
        return
    log.warning("[prefix-cmd-error] %s", error)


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
    log.exception("[cmd-error] %s", error)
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
_PRESENCE_UPDATE_TASK: asyncio.Task | None = None
_PRESENCE_PENDING_KIND: str | None = None


def _schedule_presence_update(prefer_kind: str | None = None) -> None:
    """Queue one coalesced background refresh; callers never wait for Discord I/O."""
    global _PRESENCE_UPDATE_TASK, _PRESENCE_PENDING_KIND
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if not bot.is_ready():
        return
    if prefer_kind is not None:
        _PRESENCE_PENDING_KIND = prefer_kind
    if _PRESENCE_UPDATE_TASK is None or _PRESENCE_UPDATE_TASK.done():
        _PRESENCE_UPDATE_TASK = loop.create_task(
            _drain_presence_updates(), name="smart-presence-refresh")


async def _drain_presence_updates() -> None:
    """Serialize and coalesce queued presence changes outside event handlers."""
    global _PRESENCE_UPDATE_TASK, _PRESENCE_PENDING_KIND
    try:
        while True:
            prefer_kind = _PRESENCE_PENDING_KIND
            _PRESENCE_PENDING_KIND = None
            try:
                await _apply_smart_presence(prefer_kind=prefer_kind)
            except Exception:
                log.exception("Unable to refresh dynamic bot presence")
            if _PRESENCE_PENDING_KIND is None:
                return
    finally:
        _PRESENCE_UPDATE_TASK = None


def push_presence_alert(kind: str, text: str, ttl_seconds: int = 7200,
                        status: discord.Status = discord.Status.online):
    """Save a short-lived alert and enqueue a non-blocking presence refresh."""
    clean = (text or "").strip()[:110]
    if not clean:
        return
    runtime_cache.bounded_store(
        _PRESENCE_ALERTS, kind,
        (clean, time.time() + max(60, int(ttl_seconds)), status), max_entries=64)
    _schedule_presence_update(prefer_kind=kind)


async def _set_presence_activity(text: str, status: discord.Status) -> None:
    """Send a length-bounded, BiDi-safe activity update through the background worker."""
    activity_text = C.bidi_fit(text, 128)
    try:
        await bot.change_presence(
            status=status, activity=discord.CustomActivity(name=activity_text))
    except Exception:
        try:
            await bot.change_presence(
                status=status,
                activity=discord.Activity(type=discord.ActivityType.watching, name=activity_text))
        except Exception:
            log.exception("Discord rejected the dynamic presence update")


async def _apply_smart_presence(prefer_kind: str | None = None):
    """Build a short dynamic status from cached guild data; perform no DB/network reads."""
    global _PRESENCE_TICK
    if not bot.is_ready():
        return
    now = time.time()
    # حذف الإشعارات المنتهية
    for k in [k for k, (_, exp, _) in list(_PRESENCE_ALERTS.items()) if now >= exp]:
        _PRESENCE_ALERTS.pop(k, None)

    guild = next((g for g in bot.guilds if g.id in C.ALLOWED_GUILD_IDS), None) or (bot.guilds[0] if bot.guilds else None)
    members_cnt = (guild.member_count or len(guild.members)) if guild else 0
    # Cache-only O(channel-count) snapshot; no per-member scan, DB access or HTTP work.
    voice_cnt = sum(
        len(getattr(channel, "members", ()) or ())
        for channel in (guild.voice_channels if guild else ())
    )

    # Show a just-arrived alert first; the queue worker keeps the caller non-blocking.
    if prefer_kind and prefer_kind in _PRESENCE_ALERTS:
        txt, _, status = _PRESENCE_ALERTS[prefer_kind]
        await _set_presence_activity(txt, status)
        return

    # بناء قائمة الإشعارات الدورية الحية (أولوية للإشعارات النشطة ثم الإحصائيات الحية)
    slides: list[tuple[str, discord.Status]] = []
    for k in ("live", "announce", "shop", "mvp", "join"):
        if k in _PRESENCE_ALERTS:
            txt, _, st = _PRESENCE_ALERTS[k]
            slides.append((txt, st))

    slides.extend([
        (f"🔥 {C.SERVER_NAME} • {members_cnt} عضو | /help", discord.Status.online),
        (f"🎙️ في القنوات الصوتية: {voice_cnt} • /gameroom", discord.Status.online),
        ("ℹ️ عن البوت • /about | /help", discord.Status.online),
        ("🏆 لوحة الشرف • /leaderboard | /profile", discord.Status.online),
        ("🎁 مكافأتك ومهامك اليومية • /daily", discord.Status.online),
        ("🛡️ محمي بـ Auto-Shield 24/7 • CB Pro", discord.Status.online),
    ])

    text, status = slides[_PRESENCE_TICK % len(slides)]
    _PRESENCE_TICK += 1
    await _set_presence_activity(text, status)


@tasks.loop(seconds=75)
async def presence_rotator_task():
    _schedule_presence_update()


@presence_rotator_task.before_loop
async def _before_presence():
    await bot.wait_until_ready()


async def _enforce_guild_lock(guild: discord.Guild) -> bool:
    """يقفل البوت على السيرفرات المصرّح بها فقط — يغادر أي سيرفر دخيل فورًا ويُبلغ المالك في الخاص."""
    if not C.STRICT_GUILD_LOCK or guild.id in C.ALLOWED_GUILD_IDS:
        return True
    # إصلاح L32: تنبيه قفل السيرفر عبر الـ logger بدل الطباعة الخام على الكونسول.
    log.warning("[Guild-Lock] محاولة إضافة البوت لسيرفر غير مصرّح به: %s (%s) — مغادرة فورية!",
                guild.name, guild.id)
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
    n_tables = maintenance.table_names_count(_db)
    print(f"🗄️ قاعدة البيانات: {C.DB_FILE} (WAL) — جداول: {n_tables}")
    print(f"🕒 التوقيت: {C.TIMEZONE} (توقيت مصر — مع توقيت ديسكورد الديناميكي لكل عضو)")
    print(f"🔒 قفل السيرفر: {'مفعّل ✅ (' + ', '.join(str(x) for x in sorted(C.ALLOWED_GUILD_IDS)) + ')' if C.STRICT_GUILD_LOCK else 'مفتوح'}")
    print("🛡️ Auto-Shield: مصيدة + فلتر شتائم متدرج + سبام + طوارئ + دخول + روابط + Anti-Nuke")
    print("🛒 المتجر: حماية مزدوجة (لفل 5+ وتذكرة صفقة)")
    print("🎁 أنظمة: الروومات الذكية + فويس مؤقت + تتبع دعوات + "
          "أوائل الشهر + إشعارات حالة Pro + مراقبة الألعاب المجانية", flush=True)
    if C.PURGE_EXPIRED_ENABLED:
        print("⚠️ صيانة purge_expired مفعّلة بشكل مستقل عبر PURGE_EXPIRED_ENABLED=1.", flush=True)
    else:
        print("ℹ️ صيانة purge_expired متوقفة بشكل مستقل افتراضيًا.", flush=True)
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
                runtime_cache.bounded_add(_STAFF_AUTH_RECONCILED, g.id, max_entries=512)
        # حماية: فشل أي خطوة إقلاع للسيرفر ما يوقفش باقي السيرفرات ولا mark_ready
        # (مرتين إقلاع فاشل متتالي = supervisor يعمل rollback لتحديث سليم)
        try:
            await _refresh_invites(g)
        except Exception:  # noqa: BLE001 — يكمل باقي السيرفرات بأمان
            log.exception("[Startup invite refresh] guild %s failed safely", g.id)
        # إصلاح M30: الدعوات وقايمة الستريمرز عمل REST ثقيل — يشتغلوا مرة واحدة عند
        # الإقلاع الأول فقط، مش في كل on_ready بعد كل قطع اتصال قصير.
        # إصلاح: قايمة الستريمرز في لوحة الرتب بترجع فاضية بعد restart — بنحدثها هنا
        try:
            await refresh_streamer_select(g)
        except Exception:  # noqa: BLE001 — يكمل باقي السيرفرات بأمان
            log.exception("[Startup streamer select refresh] guild %s failed safely", g.id)
        # الروومات الذكية + روومات الألعاب: تنظيف اليتيمة مرة واحدة عند الإقلاع (ليس عند كل reconnect)
        if g.id not in _BOOT_RECONCILED:
            runtime_cache.bounded_add(_BOOT_RECONCILED, g.id, max_entries=512)
            # لو البوت شغّال عالميًا (بدون GUILD_ID): نحذف أي أوامر guild قديمة مكررة في السيرفر
            if not C.GUILD_ID and bot.application_id:
                try:
                    await bot.http.bulk_upsert_guild_commands(bot.application_id, g.id, [])
                except Exception:
                    pass
            try:
                await smart_reconcile(g)
            except Exception:  # noqa: BLE001 — يكمل باقي السيرفرات بأمان
                log.exception("[Startup smart rooms reconcile] guild %s failed safely", g.id)
            try:
                await game_rooms_reconcile(g)
            except Exception:  # noqa: BLE001 — يكمل باقي السيرفرات بأمان
                log.exception("[Startup game rooms reconcile] guild %s failed safely", g.id)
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
    _schedule_presence_update()
    await asyncio.to_thread(update_recovery.mark_ready, update_recovery._BASE_DIR)
    await _notify_updater_rollback()


def _get_xp_sync(guild_id: int, user_id: int) -> int:
    return int(xp_store.read_balance(_db, guild_id, user_id))


# تسجيل أوامر وميزات Social على نفس شجرة الأوامر وقاعدة البيانات
F = Social(bot, _db, {
    "db_add_xp": db_add_xp,
    "award_xp_async": award_xp_async,
    "level_of": level_of,
    "grant_level_roles": grant_level_roles,
    "get_xp": _get_xp_sync,
    "staff_level": staff_level,
    "find_text_channel": find_text_channel,
    "SuggestionView": SuggestionView,
    "send_rank_help": send_rank_help_ephemeral,
    "send_quick_level": send_quick_level_ephemeral,
    "format_outgoing_view": _format_outgoing_view,
    "panel_component_signature": _panel_component_signature,
}, _SafeView, _SafeModal)


def start_bot():
    runtime_logging.configure_logging(log_file=C.LOG_FILE, max_bytes=C.LOG_MAX_BYTES)
    if not C.TOKEN:
        print("⚠️ حط التوكن في متغير البيئة DISCORD_TOKEN أو BOT_TOKEN (أو ملف .env)", flush=True)
        print("   discord.com/developers/applications → Bot → Reset Token", flush=True)
        return
    C.validate_startup()
    bot.run(C.TOKEN)
    if _RESTART_AFTER_CLOSE:
        print("🔄 إعادة تشغيل العملية بالنسخة الجديدة الآن...", flush=True)
        os.execv(sys.executable, [sys.executable] + sys.argv)


if __name__ == "__main__":
    start_bot()
