"""Administrative previews, update routing and confirmed wipe workflow.

Services and Safe UI bases are injected; import does not open a database or
contact Discord. Wipe and non-preview update scopes remain destructive.
"""
import asyncio
import gzip
import logging
import json
import shutil
import sqlite3
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from weakref import WeakValueDictionary

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config as C
import runtime_cache
import content_game_preferences
import content_outbox
import dynamic_news_games
import guild_content_settings
import game_room_identity
import game_room_reservations
import migration_readiness
import safe_source_fetch
from db import admin_reconciliation, control_access, mvp_audit, operations, room_control, shop_control, ticket_lifecycle
from db import wipe as wipe_store

log = logging.getLogger(__name__)

# ── سياسة النسخ الاحتياطي (قرار المالك المحدّث) ──
# ممنوع نهائيًا أي ملف دائم داخل ملفات البوت على الاستضافة. المسموح الوحيد:
# لقطة مؤقتة في مجلد النظام المؤقت (خارج ملفات البوت) تُرفع كمرفق في رد خاص
# للمالك ثم تُحذف فورًا — صفر مساحة دائمة، صفر ملفات محفوظة على الموقع.
_BACKUP_MAX_BYTES = 24 * 1024 * 1024  # حد مرفقات ديسكورد العملي (25MB) بهامش أمان


def _create_db_snapshot(db_path: str, tmp_dir: str) -> tuple[Path, Path]:
    """لقطة SQLite متسقة + ضغط gzip داخل مجلد النظام المؤقت فقط.

    sqlite3 backup API ينتج لقطة متسقة حتى مع WAL أثناء تشغيل البوت، والملف
    يُكتب في tmp_dir الخارجي عن ملفات البوت نهائيًا ولا يلمس مجلد المشروع.
    يرجع (مسار اللقطة الخام، مسار الملف المضغوط المُرسل).
    """
    src = Path(db_path)
    if not src.is_file():
        raise FileNotFoundError(f"قاعدة البيانات غير موجودة: {db_path}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    snapshot_path = Path(tmp_dir) / f"clan_brothers_{stamp}.sqlite"
    gz_path = snapshot_path.with_name(snapshot_path.name + ".gz")
    ro = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    dst = sqlite3.connect(snapshot_path)
    try:
        ro.backup(dst)
    finally:
        dst.close()
        ro.close()
    with open(snapshot_path, "rb") as f_in, gzip.open(gz_path, "wb", compresslevel=6) as f_out:
        shutil.copyfileobj(f_in, f_out)
    return snapshot_path, gz_path


_CONTROL_CATEGORIES = (
    ("community", "المجتمع", "الخبرة والدعوات والجلسات"),
    ("gaming_rooms", "الألعاب والغرف", "مدخل اللعب والغرف والتنظيف وLFG"),
    ("creators", "صنّاع المحتوى", "مراقبة البث وإدارة قنوات الصنّاع"),
    ("support_shop", "الدعم والمتجر", "التذاكر والمتجر وملاحظات الخدمة"),
    ("moderation", "الإشراف والحماية", "الحماية ومراقبة وضع الطوارئ"),
    ("operations", "التشغيل والصيانة", "الصحة والمهام والصيانة"),
)

# Explicit inventory of every scheduled loop plus the event-driven controls that
# operators need to see. Runtime controls are process-local and never edit .env.
_CONTROL_SERVICES = (
    {"key": "community.message_xp", "category": "community", "title": "خبرة الرسائل",
     "description": "خبرة الرسائل عبر معالج الرسائل الأساسي؛ لا يوجد مفتاح إيقاف مستقل آمن.",
     "mode": "event", "event_paths": ("bot.on_message",)},
    {"key": "community.voice_xp", "category": "community", "title": "خبرة الفويس",
     "description": "خبرة الفويس المجدولة؛ تشغيلها يمنح نقاطًا وقد يحدّث رتب الأعضاء.",
     "mode": "task", "task_paths": ("voice_xp_task",), "action": "task",
     "confirm_enable": True, "confirm_disable": True,
     "risk": "قد تُمنح خبرة أو تتغير رتب أثناء دورة جارية."},
    {"key": "community.sessions", "category": "community", "title": "مجدول الجلسات",
     "description": "تذكيرات الجلسات الخاصة وتحديث حالة الموعد؛ لا ينشئ غرفًا خارج المدخل المركزي.",
     "mode": "task", "task_paths": ("F.session_scheduler_task",), "action": "task",
     "confirm_enable": True, "confirm_disable": True,
     "risk": "قد يرسل تذكيرات خاصة ويحدّث حالات الجلسات."},
    {"key": "community.invites", "category": "community", "title": "تتبّع الدعوات",
     "description": "تسجيل أحداث الدعوات والترحيب عبر مستمعات الأحداث؛ لا يُوقف من اللوحة.",
     "mode": "event", "event_paths": ("bot.on_invite_create", "bot.on_invite_delete")},

    {"key": "gaming_rooms.entry", "category": "gaming_rooms", "title": "مدخل غرف الألعاب المركزي",
     "description": "يتطلب مدخلًا نصيًا وحيدًا داخل فئة Gaming وحيدة؛ فحص من الكاش فقط.",
     "mode": "entry", "route": "rooms"},
    {"key": "gaming_rooms.reservations", "category": "gaming_rooms", "title": "حارس حجز المالك",
     "description": "قيد المالك الدائم لمسارات إنشاء الغرف؛ الإعداد يحتاج مراجعة migration وتشغيلًا معتمدًا.",
     "mode": "reservation", "route": "rooms",
     "required_schema": ("game_room_reservations", "game_room_owner_reservations",
         "game_room_creation_guards")},

    {"key": "gaming_rooms.cleanup", "category": "gaming_rooms", "title": "التنظيف التلقائي للغرف",
     "description": "قد يحذف غرفًا خالية؛ متاح فقط مع الحجز المحروس ومخططه المطابق.",
     "mode": "room_cleanup", "action": "room_cleanup",
     "task_paths": ("temp_voice_cleanup", "smart_room_cleanup", "game_room_cleanup",
         "_rooms_subsystem.components.guarded_room_cleanup"),
     "required_schema": ("game_room_reservations", "game_room_owner_reservations",
         "game_room_creation_guards", "game_room_cleanup_attempts"),
     "confirm_enable": True, "confirm_disable": True,
     "risk": "التشغيل يحذف غرف Discord بعد المهلة؛ الإيقاف قد يترك عملية بدأت بالفعل قيد المراجعة."},
    {"key": "gaming_rooms.lfg", "category": "gaming_rooms", "title": "إشعارات LFG",
     "description": "إشعارات خاصة اختيارية للمشتركين؛ التبديل مؤقت للعملية ويؤثر في كل السيرفرات.",
     "mode": "flag", "flag_scope": "config", "flag": "LFG_NOTIFICATIONS_ENABLED",
     "required_schema": ("lfg_interests", "lfg_notification_receipts"), "action": "flag",
     "confirm_enable": True, "risk": "قد يرسل رسائل خاصة للمشتركين المؤهلين."},
    # إصلاح L40: الناشر القديم للعروض المجانية أُزيل من قائمة اللوحة تمامًا؛
    # مساره متوقف نهائيًا في الاستضافة (_LEGACY_FREE_GAME_PUBLISH_ENABLED=False) — عرضه
    # كعنصر "محجوب" كان يوحي بأنه خدمة حية قابلة للفتح، وهو ما لم يعد صحيحًا.
    {"key": "gaming_rooms.room_backfill", "category": "gaming_rooms", "title": "استيراد الغرف القديمة",
     "description": "استيراد الغرف القديمة متوقف إلى حين اعتماد Staging؛ ليس تشغيلًا آمنًا من اللوحة.",
     "mode": "policy", "policy_path": "_GAME_ROOM_BACKFILL_ENABLED",
     "policy_reason": "الاستيراد معطّل للمراجعة؛ لا تطبق اللوحة migration أو backfill."},

    {"key": "creators.stream_monitor", "category": "creators", "title": "مراقب البث",
     "description": "يفحص حسابات الصنّاع وقد ينشر تنبيهات بث/فيديو؛ التفعيل يتطلب تأكيدًا.",
     "mode": "task", "task_paths": ("stream_watch_task",), "action": "task",
     "confirm_enable": True, "confirm_disable": True,
     "risk": "قد ينشر تنبيهات عامة؛ الإيقاف قد يقطع طلبًا جارياً."},
    {"key": "creators.auto_archive", "category": "creators", "title": "الأرشفة التلقائية للصنّاع",
     "description": "ينقل/يقفل موارد قنوات الصنّاع؛ التبديل لهذه العملية فقط ويتطلب مخطط الآثار.",
     "mode": "flag", "flag_scope": "runtime", "flag": "_STREAMER_AUTO_ARCHIVE_ENABLED",
     "required_schema": ("streamer_effect_intents", "streamer_effect_open_resource",
         "streamer_effect_intent_history", "streamer_effect_guard_streamers_insert",
         "streamer_effect_guard_streamers_update", "streamer_effect_guard_streamers_delete",
         "streamer_effect_guard_channels_insert", "streamer_effect_guard_channels_update",
         "streamer_effect_guard_channels_delete", "streamer_effect_guard_state_insert",
         "streamer_effect_guard_state_update", "streamer_effect_guard_state_delete"),
     "action": "flag", "confirm_enable": True,
     "risk": "قد يغيّر تصنيف أو صلاحيات قنوات الصنّاع؛ لن يُحذف سجل بغير تأكيد مستقل."},
    {"key": "creators.registry", "category": "creators", "title": "سجل الصنّاع",
     "description": "بيانات الصنّاع ومراجعة القنوات من السجل؛ عرض فقط ولا يكشف مفاتيح المنصات.",
     "mode": "cog", "cog": "Streamers", "route": "creator_audit"},

    {"key": "support_shop.tickets", "category": "support_shop", "title": "تذاكر الدعم",
     "description": "إنشاء ومتابعة التذاكر؛ اكتمال سجل دورة الحياة يتطلب مخطط phase16.",
     "mode": "cog_schema", "cog": "Tickets", "required_schema": ("ticket_lifecycle",)},
    {"key": "support_shop.shop", "category": "support_shop", "title": "خدمات المتجر",
     "description": "إدارة سجل الخدمات؛ الحفظ يتطلب تأكيدًا ولا ينشر أو يحدّث بطاقة Discord.",
     "mode": "cog_schema", "cog": "Shop", "required_schema": ("shop_service_controls",
         "shop_service_attempts", "shop_service_attempts_service"), "route": "shop"},
    {"key": "support_shop.feedback", "category": "support_shop", "title": "طلبات تقييم التذاكر",
     "description": "طلبات تقييم خاصة بعد إغلاق التذكرة؛ الإعداد مؤقت للعملية ويؤثر في كل السيرفرات.",
     "mode": "flag", "flag_scope": "config", "flag": "TICKET_FEEDBACK_ENABLED",
     "required_schema": ("ticket_lifecycle", "ticket_rating_requests", "idx_ticket_ratings_state"),
     "action": "flag", "confirm_enable": True,
     "risk": "قد يرسل طلب تقييم خاصًا بعد إغلاق تذكرة."},

    {"key": "moderation.protection", "category": "moderation", "title": "حماية الرسائل",
     "description": "فلاتر الرسائل والحماية الأساسية محمّلة مع on_message؛ لا يوجد إيقاف شامل آمن.",
     "mode": "event", "event_paths": ("bot.on_message",)},
    {"key": "moderation.anti_nuke", "category": "moderation", "title": "مستمع تدقيق Anti-Nuke",
     "description": "مستمع سجل التدقيق؛ يحتاج Discord moderation intent، ولا يكشف هوية منفذي الأحداث.",
     "mode": "audit_event", "event_paths": ("bot.on_audit_log_entry_create",)},
    {"key": "moderation.lockdown_watchdog", "category": "moderation", "title": "مراقب وضع الطوارئ",
     "description": "يفك الطوارئ بعد هدوء المدة المحددة؛ تعطيله قد يُبقي السيرفر مقفولًا.",
     "mode": "task", "task_paths": ("_moderation_subsystem.components.lockdown_watchdog",),
     "action": "task", "confirm_enable": True, "confirm_disable": True,
     "risk": "قد يغيّر حالة الطوارئ؛ تأكد من حالة القفل قبل الإيقاف."},
    {"key": "moderation.auto_slow", "category": "moderation", "title": "السلو مود التلقائي",
     "description": "يغيّر slowmode لقنوات الشات حسب الضغط؛ لا يحذف رسائل أو قنوات.",
     "mode": "task", "task_paths": ("auto_slow_task",), "action": "task",
     "confirm_enable": True, "risk": "سيعدّل إعداد slowmode للقنوات المراقبة."},

    {"key": "operations.health", "category": "operations", "title": "مراقب الصحة والمهام",
     "description": "قراءات الذاكرة والاتصال والمهام؛ عرض فقط ولا يغيّر النظام.",
     "mode": "command", "command": "health_cmd", "route": "health"},
    {"key": "operations.stats", "category": "operations", "title": "إحصاءات الأعضاء الحية",
     "description": "يحدّث اسم قناة الإحصاءات دوريًا؛ يحتاج تأكيدًا عند تشغيله يدويًا.",
     "mode": "task", "task_paths": ("stats_task",), "action": "task",
     "confirm_enable": True, "risk": "سيعدّل اسم قناة الإحصاءات في Discord."},
    {"key": "operations.mvp_spotlight", "category": "operations", "title": "بطاقة نجم الأسبوع/الشهر",
     "description": "قد ينشر بطاقات نجم الأسبوع/الشهر؛ يتطلب تأكيدًا قبل تشغيل المهمة.",
     "mode": "task", "task_paths": ("mvp_spotlight_task",), "action": "task",
     "confirm_enable": True, "confirm_disable": True,
     "risk": "قد ينشر بطاقة عامة ويحدّث سجل الدورة؛ الإيقاف قد يقطع إرسالًا جارياً."},
    {"key": "operations.janitor", "category": "operations", "title": "منظّف الذاكرة",
     "description": "تنظيف كاشات العملية المحدودة؛ لا يحذف رسائل أو بيانات دائمة.",
     "mode": "task", "task_paths": ("memory_janitor_task",), "action": "task"},
    {"key": "operations.presence", "category": "operations", "title": "مبدّل حالة البوت",
     "description": "يحدّث حالة وجود البوت؛ لا يرسل رسائل أو يغيّر بيانات أعضاء.",
     "mode": "task", "task_paths": ("presence_rotator_task",), "action": "task"},
    {"key": "operations.purge_expired", "category": "operations", "title": "تنظيف الصفوف المنتهية",
     "description": "صيانة SQLite قد تحذف سجلات منتهية؛ افتراضيًا متوقفة وتحتاج تأكيدًا مستقلًا.",
     "mode": "flag_task", "flag_scope": "config", "flag": "PURGE_EXPIRED_ENABLED",
     "task_paths": ("purge_expired_task",), "action": "flag_task",
     "confirm_enable": True, "confirm_disable": True,
     "risk": "سيحذف صفوفًا من قاعدة SQLite؛ لا يمكن استعادتها من اللوحة."},
    {"key": "operations.daily_summary", "category": "operations", "title": "ملخص العمليات اليومي",
     "description": "ينشر ملخصًا تجميعيًا واحدًا يوميًا؛ الإيصال يحجز النتيجة المجهولة للمراجعة.",
     "mode": "flag_task", "flag_scope": "config", "flag": "OPERATIONS_DAILY_SUMMARY_ENABLED",
     "task_paths": ("_admin_subsystem.components.daily_operations_task",),
     "required_schema": ("admin_daily_summary_receipts", "verification_events",
         "anti_nuke_events", "ticket_lifecycle", "idx_verification_events_day",
         "idx_anti_nuke_events_day", "idx_ticket_lifecycle_day"),
     "action": "flag_task", "confirm_enable": True, "confirm_disable": True,
     "risk": "سينشر ملخصًا في قناة العمليات عند موعده؛ الإيقاف قد يقطع دورة جارية."},
    {"key": "operations.content_publisher", "category": "operations", "title": "ناشر المحتوى المحروس",
     "description": "ينشر مصادر المحتوى المهيأة والمفعّلة فقط؛ يلزم المخطط وقناة لكل مصدر.",
     "mode": "flag_task", "flag_scope": "config", "flag": "CONTENT_AUTOPUBLISH_ENABLED",
     "task_paths": ("_content_subsystem.components.guarded_content_task",),
     "required_schema": ("content_outbox", "guild_content_settings",
         "guild_content_game_preferences", "content_outbox_message_unique"),
     "action": "flag_task", "confirm_enable": True, "confirm_disable": True,
     "risk": "قد ينشر محتوى عامًا؛ الإعداد يؤثر في كل السيرفرات لهذه العملية."},
    {"key": "operations.member_content_notifications", "category": "operations", "title": "رسائل المحتوى الخاصة للأعضاء",
     "description": "يرسل أخبار Steam وعروضًا مطابقة لمعرّف Steam فقط للأعضاء الذين اشتركوا بأنفسهم؛ لا يرسل عروضًا عامة بالمطابقة التقريبية.",
     "mode": "flag_task", "flag_scope": "config", "flag": "MEMBER_CONTENT_NOTIFICATIONS_ENABLED",
     "task_paths": ("_content_subsystem.components.member_content_notifications_task",),
     "required_schema": ("member_content_subscriptions", "member_content_subscriptions_game",
         "member_content_notification_receipts", "member_content_notification_user_rate",
         "member_content_notification_guild_rate"),
     "action": "flag_task", "confirm_enable": True, "confirm_disable": True,
     "risk": "سيرسل رسائل خاصة للمشتركين فقط؛ حد أقصى 20 محاولة لكل سيرفر في الدورة و40 إجمالًا لكل البوت بالدورة، و40 لكل سيرفر بالساعة."},
    {"key": "operations.guild_lock", "category": "operations", "title": "قائمة السيرفرات المصرّح بها",
     "description": "قفل أمني يمنع استخدام البوت خارج السيرفرات المصرح بها؛ القراءة فقط من هذه اللوحة.",
     "mode": "read_flag", "flag_scope": "config", "flag": "STRICT_GUILD_LOCK"},
    {"key": "operations.legacy_channel_cleanup", "category": "operations", "title": "تنظيف القنوات القديمة",
     "description": "تنظيف منشورات قديمة؛ مغلق افتراضيًا ويحتاج تأكيدًا قبل تفعيله.",
     "mode": "flag", "flag_scope": "runtime", "flag": "_LEGACY_CHANNEL_CLEANUP_ENABLED",
     "action": "flag", "confirm_enable": True,
     "risk": "قد يحذف منشورات/رسائل قديمة وفق مسار التنظيف الحالي."},
    {"key": "operations.auto_migrations", "category": "operations", "title": "ترحيلات بدء التشغيل",
     "description": "فحص schema للقراءة فقط؛ التطبيق عند بدء التشغيل فقط ولا تنفّذ اللوحة أي migration.",
     "mode": "migrations", "route": "schema"},
    {"key": "operations.self_deploy", "category": "operations", "title": "سياسة النشر",
     "description": "لا تحديث ذاتي ولا تنزيل ملفات وقت التشغيل ولا أي backup دائم على القرص؛ النشر حصريًا عبر push على main والاستضافة تعيد البناء تلقائيًا.",
     "mode": "policy", "policy_reason": "قرار نهائي من المالك: النشر عبر GitHub فقط — إزالة المُحدّث الذاتي بالكامل؛ /db_backup هو مسار النسخ الوحيد (لقطة مؤقتة في temp تُرسل لديسكورد وتُحذف فورًا، بلا أي ملف دائم)."},
)

_CONTROL_SERVICE_BY_KEY = {item["key"]: item for item in _CONTROL_SERVICES}
_CONTROL_CATEGORY_BY_KEY = {item[0]: item for item in _CONTROL_CATEGORIES}
# إصلاح L3: ثابت _CONTROL_STATES أُزيل — لا مستهلك حقيقي له في الكود (الحالات تُشتق
# داخل _service_snapshot نفسها) وكان مستخدمًا في الاختبارات فقط.


class _Runtime:
    def __init__(self, bindings):
        self._bindings = bindings

    def __getattr__(self, name):
        try:
            return self._bindings[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _make_components(runtime, _SafeView, _SafeModal):
    """Bind host dependencies and safety bases without importing the bot."""
    def _resolve_control_path(path):
        if not isinstance(path, str) or not path:
            raise ValueError("Invalid control path")
        if "." not in path:
            return getattr(runtime, path)
        parts = path.split(".")
        root = parts.pop(0)
        if root == "bot":
            value = runtime.bot
        elif root == "config":
            value = C
        else:
            value = getattr(runtime, root)
        for part in parts:
            value = getattr(value, part)
        return value


    async def _read_control_schema():
        try:
            return dict(await asyncio.to_thread(migration_readiness.inspect, C.DB_FILE))
        except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError):
            log.warning("Owner service dashboard schema snapshot unavailable")
            return None


    def _control_schema_state(required, schema):
        if not required:
            return None
        if not isinstance(schema, dict):
            return "UNKNOWN"
        states = [schema.get(name) for name in required]
        if any(state == "missing" for state in states):
            return "NEEDS MIGRATION"
        if any(state == "review" for state in states):
            return "BLOCKED"
        if any(state != "matching" for state in states):
            return "UNKNOWN"
        return "ON"


    def _control_task_snapshot(paths):
        if not paths:
            return (), False, None, False
        found = []
        try:
            for path in paths:
                task = _resolve_control_path(path)
                if not callable(getattr(task, "is_running", None)):
                    return (), False, None, False
                found.append(task)
            running = any(task.is_running() for task in found)
            last_runs = []
            failed = False
            for task in found:
                last = getattr(task, "last_iteration", None)
                if isinstance(last, datetime):
                    last_runs.append(last)
                try:
                    failed = failed or bool(task.failed())
                except (AttributeError, TypeError, RuntimeError):
                    pass
            last_run = max(last_runs) if last_runs else None
            return tuple(found), running, last_run, failed
        except (AttributeError, TypeError, RuntimeError, ValueError):
            return (), False, None, False


    def _control_flag_value(spec):
        try:
            if spec.get("flag_scope") == "config":
                return bool(getattr(C, spec["flag"]))
            if spec.get("flag_scope") == "runtime":
                return bool(_resolve_control_path(spec["flag"]))
        except (AttributeError, KeyError, TypeError, ValueError):
            return None
        return None


    def _set_control_flag(spec, value):
        if type(value) is not bool:
            raise ValueError("Control state must be boolean")
        scope, name = spec.get("flag_scope"), spec.get("flag")
        if not isinstance(name, str) or not name:
            raise ValueError("Service has no mutable flag")
        if scope == "config":
            setattr(C, name, value)
        elif scope == "runtime":
            if name not in runtime._bindings:
                raise ValueError("Runtime flag is not bound")
            runtime._bindings[name] = value
        else:
            raise ValueError("Unsupported flag scope")


    def _control_event_state(paths):
        try:
            handlers = [_resolve_control_path(path) for path in paths]
        except (AttributeError, TypeError, ValueError):
            return "UNKNOWN", "تعذّر التحقق من مستمع الحدث من العملية الحالية."
        if not handlers or not all(callable(handler) for handler in handlers):
            return "BLOCKED", "مستمع واحد أو أكثر غير مسجل؛ لا نغيّر إعدادات الأحداث تلقائيًا."
        return "ON", "مستمعات الأحداث محمّلة؛ لا يوجد مفتاح إيقاف شامل آمن من هذه الصفحة."


    def _service_snapshot(spec, guild, schema):
        mode = spec["mode"]
        schema_state = _control_schema_state(spec.get("required_schema", ()), schema)
        task_paths = spec.get("task_paths", ())
        tasks_found, task_running, last_run, task_failed = _control_task_snapshot(task_paths)
        flag_value = _control_flag_value(spec) if spec.get("flag") else None
        state, reason, effective, active = "UNKNOWN", "حالة الخدمة غير متاحة.", False, False

        if mode == "policy":
            state = "BLOCKED"
            reason = spec.get("policy_reason", "الإجراء محجوب بمراجعة تشغيلية.")
        elif mode == "event":
            state, reason = _control_event_state(spec.get("event_paths", ()))
            effective, active = state == "ON", state == "ON"
        elif mode == "audit_event":
            state, reason = _control_event_state(spec.get("event_paths", ()))
            try:
                moderation_intent = bool(runtime.bot.intents.moderation)
            except (AttributeError, TypeError):
                moderation_intent = False
            if not moderation_intent:
                state, reason = "BLOCKED", "Discord moderation intent غير مفعّل؛ لا نعدّ المستمع فعالًا."
            effective, active = state == "ON", state == "ON"
        elif mode == "entry":
            try:
                text_channels = list(guild.text_channels)
                categories = list(guild.categories)
                entries = [channel for channel in text_channels if channel.name == C.CH_GAME_PLAY]
                # الخطة المعتمدة: مدخل إنشاء الروومات في قسم Community
                planned_parent = [category for category in categories if category.name == C.CAT_COMMUNITY]
                if len(entries) == 1 and len(planned_parent) == 1 and entries[0].category_id == planned_parent[0].id:
                    state, reason = "ON", "مدخل وحيد في قسم Community حسب الكاش؛ لا تُجرى معاينة Discord حية."
                    effective, active = True, True
                elif len(entries) > 1 or len(planned_parent) > 1:
                    state, reason = "BLOCKED", "مدخل/قسم مكرر أو ملتبس؛ افحص `/update preview_structure` قبل أي تعديل."
                else:
                    state, reason = "BLOCKED", "المدخل المركزي غير موجود داخل قسم Community وحيد."
            except (AttributeError, TypeError):
                state, reason = "UNKNOWN", "كاش القنوات أو الفئات غير متاح."
        elif mode == "reservation":
            if schema_state != "ON":
                state = schema_state or "UNKNOWN"
                reason = "مخطط حجز المالك غير مطابق أو غير مكتمل؛ اللوحة لا تطبق migration."
            else:
                effective = bool(_control_flag_value({"flag_scope": "runtime", "flag": "_GAME_ROOM_RESERVATIONS_ENABLED"}))
                active = effective
                state = "ON" if effective else "OFF"
                reason = ("حجز المالك المحروس مفعّل في هذه العملية." if effective else
                          "حجز المالك المحروس متوقف؛ يتطلب تفعيل إعداد التشغيل بعد مراجعة مستقلة.")
        elif mode == "room_cleanup":
            try:
                cleanup = runtime.room_cleanup_status()
                any_running = any(bool(cleanup.get(key)) for key in (
                    "temp_voice_running", "smart_running", "fast_running", "guarded_running"))
                configured = bool(C.GAME_ROOM_CLEANUP_ENABLED)
                reservations_enabled = bool(runtime._GAME_ROOM_RESERVATIONS_ENABLED)
                active = any_running or configured
                effective = any_running
                if schema_state != "ON":
                    state = schema_state or "UNKNOWN"
                    reason = "مخطط حجوزات/تنظيف الغرف غير جاهز؛ لا يمكن تشغيل التنظيف المحروس."
                elif not reservations_enabled:
                    state = "BLOCKED"
                    reason = "مسار حجز المالك غير مفعّل؛ لا يمكن تشغيل حذف الغرف تلقائيًا بأمان."
                else:
                    state = "ON" if any_running else "OFF"
                    reason = (f"مهام عاملة: temp={bool(cleanup.get('temp_voice_running'))}, "
                              f"smart={bool(cleanup.get('smart_running'))}, "
                              f"game={bool(cleanup.get('fast_running'))}, "
                              f"guarded={bool(cleanup.get('guarded_running'))}; "
                              f"الإعداد المحروس={configured}. الحالة لهذه العملية فقط.")
            except (AttributeError, KeyError, TypeError, ValueError, RuntimeError):
                state, reason = "UNKNOWN", "تعذّر قراءة حالة مهام تنظيف الغرف."
                active = effective = False
        elif mode == "migrations":
            if not isinstance(schema, dict):
                state, reason = "UNKNOWN", "فحص المخطط للقراءة فقط غير متاح؛ لم يتغير شيء."
            else:
                missing = sum(value == "missing" for value in schema.values())
                review = sum(value == "review" for value in schema.values())
                if review:
                    state = "BLOCKED"
                elif missing:
                    state = "NEEDS MIGRATION"
                else:
                    state = "ON" if C.AUTO_MIGRATIONS_ENABLED else "OFF"
                reason = (f"فحص مقترحات migration: {missing} مفقود، {review} للمراجعة؛ "
                          f"AUTO_MIGRATIONS_ENABLED={bool(C.AUTO_MIGRATIONS_ENABLED)}. "
                          "الفحص لا يطبق أو يوافق على أي تغيير.")
                effective, active = bool(C.AUTO_MIGRATIONS_ENABLED), bool(C.AUTO_MIGRATIONS_ENABLED)
        elif mode == "cog":
            try:
                loaded = runtime.bot.get_cog(spec["cog"]) is not None
            except (AttributeError, TypeError):
                loaded = False
            state = "ON" if loaded else "OFF"
            reason = "Cog محمّل في العملية الحالية." if loaded else "Cog غير محمّل؛ لا توجد محاولة إعادة تحميل من اللوحة."
            effective, active = loaded, loaded
        elif mode == "cog_schema":
            if schema_state != "ON":
                state = schema_state or "UNKNOWN"
                reason = "المخطط المطلوب غير مطابق أو غير مكتمل؛ لم تُجرَ أي migration."
            else:
                try:
                    loaded = runtime.bot.get_cog(spec["cog"]) is not None
                except (AttributeError, TypeError):
                    loaded = False
                state = "ON" if loaded else "OFF"
                reason = "المخطط مطابق وCog محمّل." if loaded else "المخطط مطابق لكن Cog غير محمّل."
                effective, active = loaded, loaded
        elif mode == "read_flag":
            if flag_value is None:
                state, reason = "UNKNOWN", "تعذّر قراءة الإعداد الأمني من العملية الحالية."
            else:
                effective = active = bool(flag_value)
                state = "ON" if flag_value else "OFF"
                reason = ("الإعداد مفعّل؛ تغييره يحتاج مراجعة تشغيلية خارج اللوحة."
                          if flag_value else "الإعداد متوقف؛ لا يمكن تغييره من لوحة الخدمات.")
        elif mode == "command":
            try:
                command = _resolve_control_path(spec["command"])
                loaded = callable(getattr(command, "callback", command))
            except (AttributeError, TypeError, ValueError):
                loaded = False
            state = "ON" if loaded else "UNKNOWN"
            reason = "أمر الصحة متاح للمالك." if loaded else "تعذّر التحقق من أمر الصحة."
            effective, active = loaded, loaded
        elif mode in ("task", "flag", "flag_task"):
            has_flag = bool(spec.get("flag"))
            if schema_state not in (None, "ON"):
                # A broken/missing schema must prevent enabling, but must not
                # strand an already-running service without a safe stop button.
                if has_flag and flag_value is not None:
                    effective = bool(flag_value) and (task_running if task_paths else True)
                    active = bool(flag_value) or task_running
                else:
                    effective = task_running
                    active = task_running
                state = schema_state
                reason = "المخطط المطلوب غير جاهز؛ يُمنع التشغيل ويمكن إيقاف ما هو فعال بأمان."
            elif has_flag and flag_value is None:
                state = "UNKNOWN"
                reason = "تعذّر قراءة مفتاح التشغيل من العملية الحالية."
            elif has_flag:
                effective = bool(flag_value) and (task_running if task_paths else True)
                active = bool(flag_value) or task_running
                state = "ON" if effective else "OFF"
                reason = f"مفتاح التشغيل={'ON' if flag_value else 'OFF'}"
                if task_paths:
                    reason += f"؛ المهمة={'running' if task_running else 'stopped'}."
                else:
                    reason += "؛ يتغير في الذاكرة لهذه العملية فقط."
            else:
                effective = task_running
                active = task_running
                state = "ON" if task_running else "OFF"
                reason = f"المهمة المجدولة {'تعمل' if task_running else 'متوقفة'} في العملية الحالية."
        else:
            state, reason = "UNKNOWN", "نوع حالة غير معروف؛ الإجراء مغلق."

        if mode == "room_cleanup":
            # A configured-but-stopped task remains disableable so the owner can
            # reset the process-only setting as well as pause all cleanup loops.
            active = bool(active)

        if task_paths and not tasks_found and state not in ("BLOCKED", "NEEDS MIGRATION"):
            state, reason, effective, active = "UNKNOWN", "تعذّر فحص المهمة الفعلية؛ الإجراء مغلق.", False, False

        if last_run is None:
            last_result = "غير مسجلة؛ لا توجد نتيجة دورية موثوقة بعد."
        elif task_failed:
            last_result = "آخر دورة مسجلة تشير إلى فشل المهمة."
        else:
            stamp = last_run.astimezone().strftime("%Y-%m-%d %H:%M:%S %Z") if last_run.tzinfo else last_run.isoformat()
            last_result = f"آخر دورة مجدولة: {stamp}. هذا لا يثبت اكتمال أثر Discord."
        if mode in ("event", "audit_event") or (not task_paths and mode not in ("migrations",)):
            last_result = "غير متاحة لهذا المسار؛ لا يوجد سجل نتيجة دائم موثوق."

        return {
            "key": spec["key"], "state": state, "reason": reason,
            "last_result": last_result, "effective": bool(effective), "active": bool(active),
            "flag_value": flag_value, "task_running": task_running,
            "schema_state": schema_state,
        }


    def _control_signature(snapshot):
        return (snapshot["state"], snapshot["effective"], snapshot["active"],
                snapshot["flag_value"], snapshot["task_running"], snapshot["schema_state"])


    def _control_action_error(spec, snapshot, enabled):
        if not spec.get("action"):
            return "هذه الخدمة للعرض فقط؛ لا يوجد مفتاح تحكم آمن لها."
        if enabled:
            if snapshot["effective"]:
                return "الخدمة تعمل بالفعل؛ حدّث الصفحة قبل إعادة المحاولة."
            if snapshot["state"] in ("BLOCKED", "NEEDS MIGRATION", "UNKNOWN"):
                return snapshot["reason"]
            if spec["mode"] == "room_cleanup" and not runtime._GAME_ROOM_RESERVATIONS_ENABLED:
                return "الحجز المحروس غير مفعّل؛ لا يمكن بدء التنظيف التلقائي."
        elif not snapshot["active"]:
            return "الخدمة متوقفة بالفعل؛ لم يتغير شيء."
        return None


    async def _apply_control_action(spec, enabled):
        if spec["action"] == "room_cleanup":
            previous = bool(C.GAME_ROOM_CLEANUP_ENABLED)
            if enabled:
                if not runtime._GAME_ROOM_RESERVATIONS_ENABLED:
                    raise ValueError("Guarded room reservations are disabled")
                C.GAME_ROOM_CLEANUP_ENABLED = True
                try:
                    result = await runtime.start_room_cleanup_tasks()
                except Exception:
                    C.GAME_ROOM_CLEANUP_ENABLED = previous
                    raise
                status = result["status"]
                if not status.get("guarded_running"):
                    C.GAME_ROOM_CLEANUP_ENABLED = previous
                    raise RuntimeError("Guarded cleanup did not start")
                return "تم طلب تشغيل التنظيف المحروس لهذه العملية فقط."
            C.GAME_ROOM_CLEANUP_ENABLED = False
            result = await runtime.stop_room_cleanup_tasks()
            requested = ", ".join(result.get("requested", ())) or "none (already stopped)"
            return f"طُلب إيقاف مهام التنظيف: {requested}. الإعداد لهذه العملية فقط."

        old_flag = _control_flag_value(spec) if spec.get("flag") else None
        task_paths = spec.get("task_paths", ())
        tasks_found, _running, _last_run, _failed = _control_task_snapshot(task_paths)
        started = []
        try:
            if spec.get("flag"):
                _set_control_flag(spec, enabled)
            for task in tasks_found:
                running = task.is_running()
                if enabled and not running:
                    task.start()
                    started.append(task)
                elif not enabled and running:
                    task.cancel()
            if not enabled:
                await asyncio.sleep(0)
        except Exception:
            if spec.get("flag") and old_flag is not None:
                _set_control_flag(spec, old_flag)
            for task in started:
                try:
                    task.cancel()
                except (AttributeError, RuntimeError):
                    pass
            raise
        return "تم تطبيق التغيير في العملية الحالية فقط؛ إعادة التشغيل تعود إلى إعدادات الاستضافة."


    async def post_daily_operations_summary(guild, target_day=None):
        """Post one aggregate report for a completed Cairo calendar day.

        A durable receipt is reserved before Discord I/O. Any uncertain send or
        result write is fenced for human review; the scheduler never retries it.
        """
        if not C.OPERATIONS_DAILY_SUMMARY_ENABLED:
            return "disabled"
        if guild is None or getattr(guild, "unavailable", False) is True:
            return "unavailable"
        now = C.now_cairo()
        if target_day is None:
            target_day = now.date() - timedelta(days=1)
        if not isinstance(target_day, date):
            return "unavailable"
        start = datetime.combine(target_day, time.min, tzinfo=C.BOT_TZ).timestamp()
        end = datetime.combine(target_day + timedelta(days=1), time.min, tzinfo=C.BOT_TZ).timestamp()
        channel = runtime.find_text_channel(guild, C.CH_ADMIN)
        if (not isinstance(channel, discord.TextChannel)
                or getattr(getattr(channel, "guild", None), "id", None) != guild.id
                or getattr(guild, "get_channel", lambda _cid: None)(channel.id) is not channel
                or getattr(guild, "me", None) is None):
            return "unavailable"
        try:
            permissions = channel.permissions_for(guild.me)
            if not permissions.view_channel or not permissions.send_messages:
                return "unavailable"
            counts = await asyncio.to_thread(operations.read_summary, C.DB_FILE, guild.id, start, end)
            attempt = await asyncio.to_thread(
                operations.claim_daily_summary, C.DB_FILE, guild.id, target_day.isoformat())
        except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError):
            log.warning("Daily operations summary unavailable; no report was sent")
            return "unavailable"
        if attempt is None:
            try:
                receipt = await asyncio.to_thread(
                    operations.read_daily_summary_receipt, C.DB_FILE, guild.id, target_day.isoformat())
            except (sqlite3.Error, OSError, ValueError, TypeError):
                return "review"
            return "sent" if receipt == "sent" else "review"
        body = (
            f"📊 **ملخص العمليات اليومي — {target_day.isoformat()}**\n"
            f"✅ تفعيلات جديدة: **{counts['verified_new']}**\n"
            f"🎫 تذاكر فُتحت: **{counts['tickets_opened']}**\n"
            f"🔒 تذاكر أُغلقت: **{counts['tickets_closed']}**\n"
            f"📂 تذاكر مفتوحة مسجلة الآن: **{counts['tickets_open_ledger']}**\n"
            f"⚠️ إغلاقات غير محسومة: **{counts['tickets_unresolved']}**\n"
            f"🛡️ تحذيرات الإشراف: **{counts['moderation_warnings']}**\n"
            f"🚨 إنذارات Anti-Nuke: **{counts['anti_nuke_alerts']}**\n"
            "يشمل الأحداث المسجلة بعد الترحيل فقط؛ الملخص تجميعي ولا يعرض معرّفات أعضاء."
        )
        try:
            message = await channel.send(content=body, allowed_mentions=discord.AllowedMentions.none(),
                                         delete_after=600)  # [إصلاح F-18] ملخص العمليات اليومي مؤقت (المعرّف يُسجّل قبل التنظيف)
            message_id = getattr(message, "id", None)
            if type(message_id) is not int or message_id <= 0:
                raise ValueError("Daily report send result could not be verified")
            await asyncio.to_thread(
                operations.mark_daily_summary_sent, C.DB_FILE, guild.id, target_day.isoformat(),
                attempt, message_id)
        except Exception:
            try:
                await asyncio.to_thread(
                    operations.mark_daily_summary_unknown, C.DB_FILE, guild.id,
                    target_day.isoformat(), attempt)
            except (sqlite3.Error, OSError, ValueError, TypeError, operations.SummaryConflict):
                log.warning("Daily operations report remains locked for manual review")
            log.warning("Daily operations report send or receipt is uncertain; no retry will occur")
            return "review"
        return "sent"


    # إصلاح L26: جدول الملخص اليومي مرة واحدة في اليوم لكل سيرفر — بدل إعادة المحاولة
    # كل ربع ساعة بعد الموعد. حالة محدودة في الذاكرة: (اليوم، عدد المحاولات المستهلكة).
    _DAILY_SUMMARY_MAX_ATTEMPTS_PER_DAY = 4   # ≈ ساعة محاولات لليوم الواحد (كل 15 دقيقة)
    _DAILY_SUMMARY_GUILD_CACHE_MAX = 64       # حد هيكلي لعدد السيرفرات المتتبّعة
    _daily_summary_day_state: dict[int, tuple[str, int]] = {}

    @tasks.loop(minutes=15)
    async def daily_operations_task():
        if not C.OPERATIONS_DAILY_SUMMARY_ENABLED:
            return
        now = C.now_cairo()
        if now.hour < C.OPERATIONS_DAILY_SUMMARY_HOUR:
            return
        target_day = now.date() - timedelta(days=1)
        day_iso = target_day.isoformat()
        for guild in list(runtime.bot.guilds):
            ran_day, attempts = _daily_summary_day_state.get(guild.id, ("", 0))
            if ran_day == day_iso and attempts >= _DAILY_SUMMARY_MAX_ATTEMPTS_PER_DAY:
                continue   # اكتملت محاولات اليوم للسيرفر ده — ما نكررش الفحص كل ربع ساعة
            try:
                result = await post_daily_operations_summary(guild, target_day)
            except Exception:  # noqa: BLE001 — استثناء غير متوقع ما يلغيش المهمة الدورية
                log.exception("Daily operations report task failed")
                continue
            if result in ("sent", "review"):
                # نتيجة نهائية محفوظة بالإيصال — لا إعادة إطلاقًا في نفس اليوم أبدًا.
                attempts = _DAILY_SUMMARY_MAX_ATTEMPTS_PER_DAY
            else:
                attempts += 1
            _daily_summary_day_state[guild.id] = (day_iso, attempts)
            if result in ("review", "unavailable"):
                log.warning("Daily operations report for guild %s needs review or is unavailable", guild.id)
            if len(_daily_summary_day_state) > _DAILY_SUMMARY_GUILD_CACHE_MAX:
                # هيكل محدود: نحذف أنظمة أيام قديمة أولًا (الترتيب = الترتيب الزمني للإضافة).
                for stale_guild in [gid for gid, (day, _n) in _daily_summary_day_state.items() if day != day_iso]:
                    _daily_summary_day_state.pop(stale_guild, None)
                while len(_daily_summary_day_state) > _DAILY_SUMMARY_GUILD_CACHE_MAX:
                    _daily_summary_day_state.pop(next(iter(_daily_summary_day_state)))


    @daily_operations_task.before_loop
    async def _before_daily_operations_task():
        await runtime.bot.wait_until_ready()


    @app_commands.command(name="operations_summary", description="📊 نشر ملخص العمليات لليوم السابق مرة واحدة")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
    async def operations_summary_cmd(interaction: discord.Interaction):
        if interaction.guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        if not C.OPERATIONS_DAILY_SUMMARY_ENABLED:
            return await interaction.response.send_message(
                "⚠️ ملخص العمليات معطّل؛ لم ننشر شيئًا.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await post_daily_operations_summary(interaction.guild)
        response = {
            "sent": "✅ نُشر ملخص اليوم السابق في غرفة العمليات..",
            "review": "⚠️ توجد مطالبة سابقة أو نتيجة ملتبسة؛ لا إعادة تلقائية. راجع غرفة العمليات والسجل يدويًا.",
            "unavailable": "⚠️ المصدر أو القناة غير متاح؛ لم ننشر شيئًا جديدًا.",
            "disabled": "⚠️ ملخص العمليات معطّل؛ لم ننشر شيئًا.",
        }.get(result, "⚠️ تعذّر تحديد نتيجة التقرير؛ راجع الإدارة.")
        return await interaction.followup.send(
            response, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    def preview_server_structure(guild):
        """Compare a limited set of setup resources with the guild cache, without I/O.

        This is not an authorization, permission, or repair plan. A missing cache
        entry is a candidate only and must never be used to auto-create resources.
        """
        categories = [C.CAT_GATEWAY, C.CAT_NEWS, C.CAT_GENERAL, C.CAT_COMMUNITY,
                      C.CAT_GAMING, C.CAT_SHOP, C.CAT_OPS, C.CAT_AFK]
        separate_game_categories = {
            f"{emoji} {name}" for emoji, name in C.GAMES
        } if C.GAME_SECTIONS_SEPARATE else set()
        if C.GAME_SECTIONS_SEPARATE:
            categories.extend(sorted(separate_game_categories))
        # مصدر واحد للحقيقة: الخطة المعتمدة CATEGORY_CHANNEL_PLAN (26 قناة)
        specs = []
        for plan_cat, plan_channels in C.CATEGORY_CHANNEL_PLAN.items():
            for plan_channel in plan_channels:
                kind = "voice" if plan_channel in C.PLAN_VOICE_CHANNELS else "text"
                specs.append((plan_cat, kind, plan_channel))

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
            if not parent_matches:
                findings.append((kind, name, "missing"))
                continue
            if len(parent_matches) != 1:
                findings.append((kind, name, "ambiguous"))
                continue
            expected = discord.TextChannel if kind == "text" else discord.VoiceChannel
            if parent in separate_game_categories:
                # Same channel labels are expected in separate game categories;
                # compare only inside this unique parent, not across sibling games.
                matches = [channel for channel in channels
                           if channel.name == name
                           and getattr(channel, "category_id", None) == parent_matches[0].id]
                if len(matches) > 1:
                    findings.append((kind, name, "ambiguous"))
                elif not matches:
                    findings.append((kind, name, "missing"))
                elif not isinstance(matches[0], expected):
                    findings.append((kind, name, "review"))
                continue

            # A duplicate name anywhere is ambiguous: do not suggest creation based on
            # a channel found in a wrong category, or on a partial cached view.
            matches = [channel for channel in channels if channel.name == name]
            if len(matches) > 1:
                findings.append((kind, name, "ambiguous"))
            elif not matches:
                findings.append((kind, name, "missing"))
            elif (not isinstance(matches[0], expected)
                  or getattr(matches[0], "category_id", None) != parent_matches[0].id):
                findings.append((kind, name, "review"))
        general_matches = [category for category in cached_categories if category.name == C.CAT_GENERAL]
        if len(general_matches) == 1:
            # الخطة المعتمدة: General يحمل كل القنوات العامة (نصية + عدّاد الأعضاء الصوتي)
            expected_general_names = set(C.CATEGORY_CHANNEL_PLAN[C.CAT_GENERAL])
            for channel in channels:
                if (isinstance(channel, (discord.TextChannel, discord.VoiceChannel))
                        and getattr(channel, "category_id", None) == general_matches[0].id
                        and channel.name not in expected_general_names):
                    findings.append(("channel", channel.name, "unexpected_in_general"))
        gaming_matches = [category for category in cached_categories if category.name == C.CAT_GAMING]
        if len(gaming_matches) == 1:
            # الخطة المعتمدة: Gaming نصي فقط (شات/أخبار/ألعاب مجانية) — الروومات تتولد في Community
            expected_gaming_text = set(C.CATEGORY_CHANNEL_PLAN[C.CAT_GAMING])
            misplaced_utility_voices = {
                C.CH_VOICE_MAIN, C.CH_TEMP_VOICE, C.CH_GAME_JOIN, C.CH_ADMIN_VOICE,
                C.CH_AFK, C.CH_STATS,
            }
            for channel in channels:
                in_gaming = getattr(channel, "category_id", None) == gaming_matches[0].id
                unexpected_text = (isinstance(channel, discord.TextChannel)
                                   and channel.name not in expected_gaming_text)
                misplaced_voice = (isinstance(channel, discord.VoiceChannel)
                                   and channel.name in misplaced_utility_voices)
                if in_gaming and (unexpected_text or misplaced_voice):
                    findings.append(("channel", channel.name, "unexpected_in_gaming"))

        if C.GAME_SECTIONS_SEPARATE:
            expected_game_section_channels = {C.GCH_CHAT, C.GCH_CLIPS}
            for category_name in sorted(separate_game_categories):
                parent_matches = [category for category in cached_categories
                                  if category.name == category_name]
                if len(parent_matches) != 1:
                    continue
                parent_id = parent_matches[0].id
                for channel in channels:
                    if (getattr(channel, "category_id", None) == parent_id
                            and channel.name not in expected_game_section_channels):
                        findings.append(("channel", channel.name, "unexpected_in_gaming"))
        else:
            for category in cached_categories:
                if category.name in {f"{emoji} {name}" for emoji, name in C.GAMES}:
                    findings.append(("category", category.name, "unexpected_in_gaming"))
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
            # المصيدة ظاهرة للغير مفعل للقراءة فقط — الكتابة للموثّقين فقط (فخ الحسابات المخترقة)
            (C.CH_TRAP, guild.default_role, {"view_channel": True, "send_messages": False}),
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
        lines = ["📋 **ملخص الترقية**"]
        try:
            findings = runtime.preview_server_structure(guild)
            lines.append(f"🏗️ الهيكل: {len(findings)} يحتاج مراجعة من الكاش — /update preview_structure")
        except (AttributeError, TypeError, ValueError):
            lines.append("⚠️ الهيكل: تعذّر الفحص")
        try:
            findings = runtime.preview_gateway_permissions(guild)
            lines.append(f"🔐 البوابة: {len(findings)} يحتاج مراجعة جزئية — /update preview_gateway")
        except (AttributeError, TypeError, ValueError):
            lines.append("⚠️ البوابة: تعذّر الفحص")
        try:
            panels = await runtime.preview_tracked_panels(guild)
            different = sum(state == "different" for _, state in panels)
            unchanged = sum(state == "unchanged" for _, state in panels)
            lines.append(f"🖼️ اللوحات المسجّلة: {different} مختلفة، {unchanged} مطابقة، "
                         f"{len(panels) - different - unchanged} تحتاج مراجعة — /update preview_panels")
        except (RuntimeError, ValueError, TypeError, sqlite3.Error, discord.HTTPException, OSError, AttributeError):
            lines.append("⚠️ اللوحات: تعذّر الفحص")
        try:
            groups, unresolved, truncated, shared = await asyncio.to_thread(
                game_room_identity.read_report, C.DB_FILE, guild.id, include_shared_channels=True)
            lines.append(f"🎮 الغرف بالسجل: {len(groups)} مجموعات مكررة، {len(unresolved)} غير مصنفة، "
                         f"{len(shared)} مراجع مشتركة{'؛ العينة مقطوعة' if truncated else ''} — /game_room_audit")
        except (sqlite3.Error, OSError, ValueError, TypeError):
            lines.append("⚠️ الغرف: تعذّر الفحص")
        try:
            creators, channels, truncated = await asyncio.to_thread(runtime.streamer_audit.snapshot, C.DB_FILE, guild.id)
            summary = runtime.streamer_audit.summarize(
                creators, channels, {c.id for c in guild.categories}, {c.id for c in guild.text_channels},
                set(C.PLATFORM_META), channel_parents={c.id: c.category_id for c in guild.text_channels})
            issues = sum(summary[key] for key in (
                "category_unavailable", "channel_unavailable", "invalid_platforms", "invalid_channels",
                "duplicate_channels", "orphan_rows", "shared_categories", "wrong_category",
                "missing_expected", "unexpected_active"))
            lines.append(f"📺 الصنّاع: {summary['creators']}، مؤشرات مراجعة: {issues}"
                         f"{'؛ العينة مقطوعة' if truncated else ''} — /streamer_audit")
        except (sqlite3.Error, OSError, TypeError, ValueError, AttributeError):
            lines.append("⚠️ الصنّاع: تعذّر الفحص")
        try:
            counts, truncated = await asyncio.to_thread(game_room_reservations.audit_ledger, C.DB_FILE, guild.id)
            issues = sum(counts[key] for key in (
                "reserved", "unknown", "invalid_intents", "unresolved_rooms", "duplicate_games",
                "untracked_rooms", "stale_recorded", "unpaired_pending", "orphan_owner_locks",
                "invalid_owner_locks"))
            lines.append(f"📋 حجز الغرف: مؤشرات مراجعة {issues}"
                         f"{'؛ العينة مقطوعة' if truncated else ''} — /game_room_intents")
        except (sqlite3.Error, OSError, ValueError, TypeError):
            lines.append("⚠️ حجز الغرف: غير متاح أو غير مجهز — /game_room_intents")
        try:
            counts, truncated = await asyncio.to_thread(content_outbox.audit, C.DB_FILE, guild.id)
            issues = sum(counts[key] for key in ("reserved", "unknown", "invalid", "shared_message"))
            lines.append(f"📰 سجل المحتوى: مؤشرات مراجعة {issues}"
                         f"{'؛ العينة مقطوعة' if truncated else ''} — /content_audit")
        except (sqlite3.Error, OSError, ValueError, TypeError):
            lines.append("⚠️ سجل المحتوى: غير متاح أو غير مجهز — /content_audit")
        try:
            schema = await asyncio.to_thread(migration_readiness.inspect, C.DB_FILE)
            missing = sum(state == "missing" for _, state in schema)
            review = sum(state == "review" for _, state in schema)
            lines.append(f"🗃️ مخطط الترقية: {missing} غير موجود، {review} مختلف يحتاج مراجعة — /update preview_schema")
        except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError):
            lines.append("⚠️ مخطط الترقية: تعذّر الفحص — /update preview_schema")
        lines.append("لم نعدّل شيئًا. الكاش والفحص المحدود لا يثبتان حالة السيرفر أو شمول النتائج. "
                     "للتعديل المقيد للّوحات المسجّلة اختر /update panels_diff؛ "
                     "غير المسجّل يحتاج /panel_audit و/panel_recover. "
                     "الإصلاح الشامل والصلاحيات خيارات منفصلة وقد تغيّر موارد.")
        return "\n".join(lines)


    async def _execute_update_mutation(interaction, scope):
        """Run an explicitly confirmed non-preview update scope."""
        if scope in ("pending", "full_repair"):
            migrations_done, roles_created, setup_stats, errors = await runtime.run_full_setup_repair(
                interaction.guild,
            )
            status_line = (
                "⚠️ **اكتمل جزء من الإصلاح فقط؛ راجع الملاحظات ثم أعد `/update`.**"
                if errors else
                "✅ **اكتملت مطابقة موارد /setup والتحديثات المعلّقة بنجاح.**"
            )
            lines = [
                status_line,
                "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈",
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
                # [إصلاح F-08] السقف القديم (8) كان يخفي فشلاً متعددًا — عرض موسّع مع عدّاد صادق.
                lines.append(f"\n⚠️ **أخطاء/موارد تحتاج إعادة محاولة ({len(errors)}):**")
                lines.extend(f"• {error}" for error in errors[:15])
                if len(errors) > 15:
                    lines.append(f"• … (+{len(errors) - 15} أخرى — التفاصيل الكاملة في سجلات البوت)")
                lines.append("\n⏳ العناصر الفاشلة لا تُعتبر مكتملة؛ عالج السبب ثم أعد تشغيل `/update`.")
            else:
                lines.append("\n✅ لا توجد أخطاء مُبلّغ عنها في هذه الجولة.")
            return await interaction.followup.send(
                C.bidi_fix("\n".join(lines)), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        if scope == "panels_diff":
            stats, errors = await runtime.run_panels_diff_update(interaction.guild)
            message = C.bidi_fix(
                "🖼️ **اكتمل فحص اللوحات التفاضلي (حسب البصمة الحقيقية):**\n"
                "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
                f"✏️ لوحات تغيّر محتواها وتم تحديثها: **{stats['changed']}**\n"
                f"🔒 لوحات ثابتة لم تُلمس: **{stats['unchanged']}**\n"
                f"⏭️ لوحات غير مسجّلة اتخطّت: **{stats['untracked_skipped']}**\n"
                f"⚠️ ملاحظات وفشل فحص: **{len(errors)}** — لم تُحذف نسخ تلقائيًا."
            )
            if errors:
                message += "\n" + C.bidi_fix(
                    "⚠️ ملاحظات:\n" + "\n".join(f"• {error}" for error in errors[:5]))
            return await interaction.followup.send(
                message, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if scope == "perms":
            fixed, errors = await runtime.run_fixperms(interaction.guild)
            message = C.bidi_fix(
                "🔒 **تم فحص وتحصين صلاحيات السيرفر فقط (بدون لمس أي رسالة أو لوحة)!**\n"
                "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n"
                f"🛡️ صلاحيات وقنوات تم ضبطها: **{fixed}**")
            if errors:
                message += "\n" + C.bidi_fix(
                    "⚠️ ملاحظات:\n" + "\n".join(f"• {error}" for error in errors[:5]))
            return await interaction.followup.send(
                message, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        raise ValueError("Unsupported mutation scope")


    async def _collect_update_preflight(guild, scope):
        """Build a bounded read-only preview and a stable snapshot for stale-action checks."""
        if scope in ("pending", "full_repair"):
            status = runtime.build_update_status_text(guild)
            schema = await asyncio.to_thread(migration_readiness.inspect, C.DB_FILE)
            structure = runtime.preview_server_structure(guild)
            gateway = runtime.preview_gateway_permissions(guild)
            panels = await runtime.preview_tracked_panels(guild)
            missing = sum(value == "missing" for _name, value in schema)
            review = sum(value == "review" for _name, value in schema)
            panel_counts = {state: sum(result == state for _key, result in panels)
                            for state in ("different", "unchanged", "untracked", "channel_missing",
                                          "different_channel", "message_missing", "not_bot", "unavailable")}
            summary = (
                f"مخطط: {missing} مفقود و{review} للمراجعة؛ هيكل: {len(structure)} مؤشر؛ "
                f"صلاحيات البوابة: {len(gateway)} مؤشر؛ لوحات: {panel_counts['different']} مختلفة، "
                f"{panel_counts['unchanged']} مطابقة، "
                f"{sum(panel_counts.values()) - panel_counts['different'] - panel_counts['unchanged']} تحتاج مراجعة."
            )
            visible = f"{summary}\n{status[:750]}"
            snapshot = {"scope": scope, "guild": guild.id, "status": status,
                        "schema": schema, "structure": structure, "gateway": gateway,
                        "panels": panels}
        elif scope == "panels_diff":
            panels = await runtime.preview_tracked_panels(guild)
            counts = {state: sum(result == state for _key, result in panels)
                      for state in ("different", "unchanged", "untracked", "channel_missing",
                                    "different_channel", "message_missing", "not_bot", "unavailable")}
            visible = (f"معاينة اللوحات المسجّلة فقط: {counts['different']} مختلفة، "
                       f"{counts['unchanged']} مطابقة، "
                       f"{sum(counts.values()) - counts['different'] - counts['unchanged']} تحتاج مراجعة. "
                       "لا حذف تلقائيًا؛ الإجراء لا يلمس الرسائل غير المسجّلة.")
            snapshot = {"scope": scope, "guild": guild.id, "panels": panels}
        elif scope == "perms":
            gateway = runtime.preview_gateway_permissions(guild)
            visible = (f"معاينة الصلاحيات الجزئية من الكاش: {len(gateway)} مؤشرات تحتاج مراجعة. "
                       "لا تفحص كل الأدوار أو الـ overwrites؛ لا يوجد تراجع تلقائي.")
            snapshot = {"scope": scope, "guild": guild.id, "gateway": gateway}
        else:
            raise ValueError("Unsupported mutation preview")
        signature = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        return visible[:1200], signature


    class UpdateExecutionConfirm(_SafeView):
        """Separate, one-shot owner confirmation for every mutating /update scope."""
        def __init__(self, requester_id, guild_id, scope, expected_preview):
            super().__init__(timeout=120)
            self.requester_id, self.guild_id, self.scope = requester_id, guild_id, scope
            self.expected_preview = expected_preview
            self.used = False
            self._confirmation_lock = asyncio.Lock()

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="⚠️ تأكيد التحديث", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id)
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message(
                    "⚠️ استُخدم التأكيد بالفعل؛ لا إعادة تلقائية.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await interaction.response.defer(ephemeral=True, thinking=True)
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await interaction.followup.send(
                    "🔒 انتهت الصلاحية؛ لم نبدأ التنفيذ.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            try:
                _preview, current_preview = await _collect_update_preflight(
                    interaction.guild, self.scope)
            except Exception:
                log.warning("Confirmed /update preflight is unavailable; execution blocked", exc_info=True)
                return await interaction.followup.send(
                    "⚠️ تعذّرت إعادة المعاينة؛ لم نبدأ التحديث. شغّل معاينة جديدة وراجع الحالة.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if current_preview != self.expected_preview:
                return await interaction.followup.send(
                    "⚠️ تغيّرت نتيجة المعاينة منذ طلب التأكيد؛ لم نبدأ التنفيذ. أعد المعاينة وراجع التغييرات.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await interaction.followup.send(
                    "🔒 انتهت الصلاحية بعد المعاينة؛ لم نبدأ التنفيذ.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            try:
                await _execute_update_mutation(interaction, self.scope)
            except Exception:
                log.exception("Confirmed /update outcome uncertain for scope %s", self.scope)
                await interaction.followup.send(
                    "⚠️ النتيجة غير محسومة؛ افحص الخادم والسجلات قبل أي محاولة أخرى. لا إعادة تلقائية.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id)
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message(
                    "⚠️ انتهى التأكيد.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await interaction.response.send_message(
                "تم الإلغاء؛ لم نعدّل موارد أو نطبق migration.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="update",
                      description="📋 معاينة التحديثات أو اختيار نطاق إصلاح السيرفر")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @app_commands.describe(scope="الافتراضي معاينة فقط؛ اختر نطاقًا آخر للتنفيذ")
    @app_commands.choices(scope=[
        # إصلاح L25: خيارا "pending" و"full_repair" كانا ينفّذان نفس المسار تمامًا —
        # دمجناهما في خيار واحد بالقيمة الكانونية "full_repair"، و"pending" يبقى alias
        # مقبولًا في مسارات التنفيذ/المعاينة أدناه للتوافق مع أي مستند أو سكربت قديم.
        app_commands.Choice(name="🛠️ تنفيذ الإصلاح الشامل والترحيلات", value="full_repair"),
        app_commands.Choice(name="📋 معاينة حالة التحديثات فقط (الافتراضي)", value="status"),
        app_commands.Choice(name="🧭 ملخص الترقية الشامل للمعاينة", value="review_all"),
        # [إصلاح F-10] خيار updater_status حذف من القائمة: كل رموز التحديث الذاتي
        # (الـ task والtoken والrepo وread_saved_sha) أزيلت من الكود بقرار المالك،
        # وكنده كان يضمن AttributeError في كل استدعاء.
        app_commands.Choice(name="🔎 معاينة اللوحات المسجّلة دون تعديل", value="preview_panels"),
        app_commands.Choice(name="🏗️ معاينة مبدئية للهيكل دون تعديل", value="preview_structure"),
        app_commands.Choice(name="🔐 معاينة جزئية لصلاحيات البوابة", value="preview_gateway"),
        app_commands.Choice(name="🗃️ فحص مخطط الترحيلات دون تطبيق", value="preview_schema"),
        app_commands.Choice(name="⭐ مراجعة محاولات MVP المعلقة", value="preview_mvp"),
        app_commands.Choice(name="🖼️ تحديث اللوحات المتغيّرة فقط (حسب البصمة)", value="panels_diff"),
        app_commands.Choice(name="🔒 فحص وتحصين الصلاحيات فقط", value="perms"),
    ])
    @runtime.need_level(4)
    async def update_cmd(interaction: discord.Interaction, scope: str = "status"):
        if interaction.guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)

        if scope == "status":
            return await interaction.response.send_message(
                runtime.build_update_status_text(interaction.guild), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        await interaction.response.defer(ephemeral=True, thinking=True)

        if scope in {"pending", "full_repair", "panels_diff", "perms"}:
            actions = {
                "pending": "تطبيق الترحيلات وإصلاح الهيكل",
                "full_repair": "إعادة الإصلاح الشامل",
                "panels_diff": "تحديث اللوحات المسجّلة المتغيّرة",
                "perms": "تعديل صلاحيات السيرفر",
            }
            previews = {
                "pending": "preview_schema / review_all / preview_structure",
                "full_repair": "preview_schema / review_all / preview_structure",
                "panels_diff": "preview_panels",
                "perms": "preview_gateway",
            }
            try:
                preview_text, expected_preview = await _collect_update_preflight(
                    interaction.guild, scope)
            except Exception:
                log.warning("Read-only /update preflight failed; mutation confirmation withheld", exc_info=True)
                return await interaction.followup.send(
                    "⚠️ تعذّرت المعاينة للقراءة فقط؛ لم نعرض زر التنفيذ ولم نغيّر شيئًا. "
                    "افحص حالة الخادم ثم أعد المحاولة.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            return await interaction.followup.send(
                f"🧭 **معاينة قبل التنفيذ**\n{preview_text}\n"
                f"التفاصيل الكاملة متاحة أيضًا عبر `{previews[scope]}`.\n\n"
                f"⚠️ **تأكيد مستقل مطلوب** لـ **{actions[scope]}**. قد تتغير موارد Discord أو تُطبّق migrations؛ "
                "لن يبدأ شيء قبل ضغط زر التأكيد. ستُعاد المعاينة ويُرفض التنفيذ إذا تغيّرت حالتها.",
                view=UpdateExecutionConfirm(
                    interaction.user.id, interaction.guild.id, scope, expected_preview),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        if scope == "updater_status":
            # [إصلاح F-10] النسخة القديمة كانت تستدعي رموزًا محذوفة (تحديث ذاتي مُزال
            # بقرار المالك في 7639974/10cefd2) فتضمن AttributeError — رسالة صادقة الآن
            # للمساحات المخبأة عند ديسكورد حتى تنسى الخيار.
            return await interaction.followup.send(
                "🔄 نظام التحديث التلقائي أُزيل من البوت بقرار المالك (سياسة zero-disk-backup "
                "ولا self-updater). التحديث يتم بنشر commit إلى main فيتولّى الاستضافة نشره "
                "تلقائيًا، والحالة تُتابع من لوحة الاستضافة مباشرة.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        if scope == "review_all":
            return await interaction.followup.send(
                await runtime.preview_upgrade_overview(interaction.guild), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        if scope == "preview_mvp":
            try:
                cases, truncated = await asyncio.to_thread(mvp_audit.pending_cases, C.DB_FILE, interaction.guild.id)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                log.exception("MVP review unavailable")
                return await interaction.followup.send(
                    "⚠️ مراجعة MVP غير متاحة؛ لم نغيّر شيئًا.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            lines = ["⭐ **محاولات MVP للمراجعة**"]
            # إصلاح L3: الحقلان attempted_at/lease من تقرير MVP غير مستهلكين هنا —
            # يُفكّ الاهتمام بالحقول المعروضة فقط بدل تسمية قيم مهملة.
            for kind, key, status, channel_id, *_ignored in cases:
                safe_kind = discord.utils.escape_markdown(discord.utils.escape_mentions(str(kind)))[:20]
                safe_key = discord.utils.escape_markdown(discord.utils.escape_mentions(str(key)))[:30]
                channel = "قناة محفوظة" if type(channel_id) is int and channel_id > 0 else "القناة غير معروفة"
                lines.append(f"• {safe_kind} / {safe_key}: {status} — {channel}")
            if not cases:
                lines.append("لا توجد محاولات مطابقة في هذه العينة.")
            if truncated:
                lines.append("⚠️ نتائج إضافية غير معروضة.")
            lines.append("قد تكون المحاولة جارية أو انتهت بنتيجة غامضة؛ لا يعرض هذا الفحص Discord "
                         "أو يثبت عدم الإرسال. لم نغيّر شيئًا؛ لا توجد أداة تسوية بعد.")
            return await interaction.followup.send("\n".join(lines), ephemeral=True,
                                                   allowed_mentions=discord.AllowedMentions.none())

        if scope == "preview_schema":
            try:
                schema = await asyncio.to_thread(migration_readiness.inspect, C.DB_FILE)
            except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError):
                log.warning("Migration schema preview unavailable")
                return await interaction.followup.send(
                    "⚠️ تعذّر فحص المخطط؛ لم نطبّق ترحيلًا.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            labels = {"missing": "غير موجود", "matching": "مطابق للنص المقترح", "review": "مختلف؛ يحتاج مراجعة"}
            lines = ["🗃️ **معاينة المخطط فقط**"]
            lines.extend(f"• `{name}`: {labels[state]}" for name, state in schema)
            lines.append("المطابقة النصية لا تفحص البيانات أو التكرار ولا تعني أمان الترحيل. "
                         "لم نغيّر شيئًا.")
            return await interaction.followup.send("\n".join(lines), ephemeral=True,
                                                   allowed_mentions=discord.AllowedMentions.none())

        if scope == "preview_gateway":
            try:
                findings = runtime.preview_gateway_permissions(interaction.guild)
            except (AttributeError, TypeError, ValueError):
                log.exception("Gateway permission preview failed")
                return await interaction.followup.send(
                    "❌ تعذّرت معاينة البوابة.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            labels = {"different": "تحتاج مراجعة", "role_unavailable": "رتبة غير متاحة أو مكررة",
                      "channel_unavailable": "قناة غير متاحة أو مكررة", "unavailable": "تعذّر الفحص"}
            lines = ["🔐 **معاينة جزئية من الكاش فقط**",
                     f"حالات تحتاج مراجعة: {len(findings)}."]
            for name, role, status in findings:
                safe_name = discord.utils.escape_markdown(discord.utils.escape_mentions(name))[:75]
                lines.append(f"• {safe_name} / {role}: {labels[status]}")
            lines.append("فقط القوانين والتفعيل والمصيدة لرتبتي الجميع والموثّق؛ لا تشمل الأعضاء أو كل الرتب أو الصلاحيات. لم نعدّل شيئًا.")
            return await interaction.followup.send("\n".join(lines), ephemeral=True,
                                                   allowed_mentions=discord.AllowedMentions.none())

        if scope == "preview_structure":
            try:
                findings = runtime.preview_server_structure(interaction.guild)
            except (AttributeError, TypeError, ValueError):
                log.exception("Server structure preview failed")
                return await interaction.followup.send(
                    "❌ تعذّرت معاينة الهيكل.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            lines = ["🏗️ **معاينة مبدئية من الكاش فقط**",
                     f"للمراجعة: {len(findings)} عنصر؛ لا يعني الغياب ضرورة الإنشاء."]
            labels = {
                "missing": "غير ظاهر",
                "ambiguous": "ملتبس أو مكرر",
                "review": "نوع أو قسم مختلف",
                "unexpected_in_general": "قناة زائدة في General",
                "unexpected_in_gaming": "عنصر زائد في قسم Gaming أو أجزائه",
            }
            for kind, name, status in findings[:12]:
                safe = discord.utils.escape_markdown(discord.utils.escape_mentions(name))[:75]
                lines.append(f"• {kind}: {safe} — {labels[status]}")
            if len(findings) > 12:
                lines.append("⚠️ نتائج إضافية غير معروضة.")
            lines.append("لا تشمل المعاينة الصلاحيات والترتيب والستريمرز وSticky؛ الكاش قد يكون ناقصًا. لم يُعدّل شيء.")
            return await interaction.followup.send("\n".join(lines), ephemeral=True,
                                                   allowed_mentions=discord.AllowedMentions.none())

        if scope == "preview_panels":
            try:
                results = await runtime.preview_tracked_panels(interaction.guild)
            except (RuntimeError, ValueError, TypeError, sqlite3.Error, discord.HTTPException, OSError):
                log.exception("Tracked panel preview failed")
                return await interaction.followup.send(
                    "❌ تعذّرت المعاينة.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            labels = {"unchanged": "مطابقة", "different": "مختلفة",
                      "untracked": "غير مسجّلة", "channel_missing": "القناة غير موجودة",
                      "different_channel": "مسجّلة بقناة أخرى", "message_missing": "الرسالة مفقودة",
                      "not_bot": "ليست رسالة البوت", "unavailable": "تعذّر الفحص"}
            counts = {state: sum(result_state == state for _key, result_state in results) for state in labels}
            skipped = sum(counts[state] for state in ("untracked", "channel_missing", "different_channel",
                                                       "message_missing", "not_bot", "unavailable"))
            lines = ["🔎 **معاينة اللوحات والرتب — بدون تعديل**",
                     (f"✏️ مختلفة قد تحتاج تعديلًا: {counts['different']} • مطابقة: {counts['unchanged']} • "
                      f"متخطّاة أو تحتاج مراجعة: {skipped}")]
            lines.extend(f"• `{key}`: {labels[state]}" for key, state in results)
            lines.append("⚠️ المرشّحات والالتباس يُفحصان لكل مفتاح عبر /panel_recover. "
                         "لا تشمل المعاينة Sticky أو الصلاحيات؛ ليست ضمانًا للتنفيذ أو الحذف.")
            return await interaction.followup.send(
                "\n".join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        return await interaction.followup.send(
            "⚠️ نطاق غير معروف؛ لم نعدّل شيئًا.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def control_authorized(interaction, requester_id=None):
        """Recheck owner identity and a trusted, guild-scoped founder role on every action."""
        guild = interaction.guild
        member = interaction.user
        if (guild is None or not isinstance(member, discord.Member)
                or getattr(member, "bot", True)
                or getattr(getattr(member, "guild", None), "id", None) != guild.id
                or (requester_id is not None and member.id != requester_id)):
            return False
        if member.id in C.OWNER_IDS:
            return True
        try:
            role_id = await asyncio.to_thread(control_access.founder_role_id, C.DB_FILE, guild.id, C.FOUNDER_ROLE)
        except (sqlite3.Error, OSError, TypeError, ValueError):
            log.warning("Founder role lookup unavailable; control denied")
            return False
        return role_id is not None and any(getattr(role, "id", None) == role_id for role in member.roles)


    async def deny_control(interaction):
        await interaction.response.send_message("🔒 اللوحة للمالك فقط.", ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())


    async def _claim_owner_confirmation(view, interaction, requester_id, guild_id, *, state_attr="used"):
        """Serialize a one-shot decision while preserving reauthorization semantics."""
        async with view._confirmation_lock:
            if getattr(view, state_attr, False) or view.is_finished():
                return "used"
            if (getattr(interaction.guild, "id", None) != guild_id
                    or not await control_authorized(interaction, requester_id)):
                return "unauthorized"
            setattr(view, state_attr, True)
            return None


    class ControlGameActions(_SafeView):
        """Explicit game selection, reauthorized at the write boundary."""
        def __init__(self, requester_id, guild_id, game_id):
            super().__init__(timeout=120)
            # إصلاح L24: الربط بالسيرفر + الطالب معًا — الضغطة من سيرفر آخر تُرفض.
            self.requester_id, self.guild_id, self.game_id = requester_id, guild_id, game_id

        def _bound(self, interaction):
            return (getattr(interaction.guild, "id", None) == self.guild_id)

        async def interaction_check(self, interaction):
            if (not self._bound(interaction) or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        async def apply(self, interaction, selected):
            if (not self._bound(interaction) or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await asyncio.to_thread(content_game_preferences.configure, C.DB_FILE,
                                        interaction.guild.id, self.game_id, selected)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                log.exception("Owner game preference outcome unknown")
                return await interaction.followup.send(
                    "⚠️ تعذّر تأكيد الحفظ؛ راجع الحالة.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            return await interaction.followup.send(
                f"✅ تفضيل اللعبة `{self.game_id}`: {'مختارة' if selected else 'غير مختارة'}. "
                "لم ننشر شيئًا.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="✅ اختيار اللعبة", style=discord.ButtonStyle.success)
        async def select_game(self, interaction, button):
            await self.apply(interaction, True)

        @discord.ui.button(label="⏸️ إلغاء الاختيار", style=discord.ButtonStyle.secondary)
        async def unselect_game(self, interaction, button):
            await self.apply(interaction, False)


    class ControlSourceConfirm(_SafeView):
        """One-shot confirmation before a configured content source can publish."""
        def __init__(self, requester_id, guild_id, source, expected):
            super().__init__(timeout=90)
            self.requester_id, self.guild_id = requester_id, guild_id
            self.source, self.expected = source, expected
            self.used = False
            self._confirmation_lock = asyncio.Lock()

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="⚠️ تأكيد تفعيل النشر", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id)
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message(
                    "⚠️ استُخدم التأكيد بالفعل.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await ControlSourceActions(self.requester_id, self.guild_id, self.source).apply(
                interaction, True, confirmed=True, expected=self.expected)

        @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id)
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message(
                    "⚠️ انتهى التأكيد.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await interaction.response.send_message(
                "تم الإلغاء؛ لم يتغير إعداد النشر.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class ControlSourceActions(_SafeView):
        """Toggle only a configured destination; enabling publication is confirmed."""
        def __init__(self, requester_id, guild_id, source):
            super().__init__(timeout=120)
            # إصلاح L24: الربط بالسيرفر + الطالب معًا — الضغطة من سيرفر آخر تُرفض.
            self.requester_id, self.guild_id, self.source = requester_id, guild_id, source

        def _bound(self, interaction):
            return (getattr(interaction.guild, "id", None) == self.guild_id)

        async def interaction_check(self, interaction):
            if (not self._bound(interaction) or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        async def apply(self, interaction, enabled, *, confirmed=False, expected=None):
            if (not self._bound(interaction) or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            if self.source not in {"epic-free", "steam-free", "gog-free", *(f"steamnews-{game}" for game in safe_source_fetch.supported_news_games())}:
                return await interaction.response.send_message("❌ مصدر غير مدعوم.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                snapshot = await asyncio.to_thread(
                    guild_content_settings.read, C.DB_FILE, interaction.guild.id, self.source)
                channel_id, current_enabled = snapshot
                target = interaction.guild.get_channel(channel_id) if channel_id else None
                if channel_id is None or (enabled and (not isinstance(target, discord.TextChannel)
                        or not guild_content_settings.can_send_embeds(interaction.guild, target))):
                    return await interaction.followup.send(
                        "⚠️ الوجهة غير متاحة أو غير مهيأة؛ استخدم `/content_settings`.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                if expected is not None and snapshot != expected:
                    return await interaction.followup.send(
                        "⚠️ تغيّرت الوجهة أو حالة المصدر منذ المعاينة؛ لم نغيّر شيئًا.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                if enabled and not current_enabled and not confirmed:
                    return await interaction.followup.send(
                        f"⚠️ **تأكيد مستقل مطلوب** لتفعيل `{self.source}`. قد ينشر محتوى عامًا "
                        f"إذا كان مفتاح النشر العام {'مفعّلًا' if C.CONTENT_AUTOPUBLISH_ENABLED else 'مفعّلًا لاحقًا'}. "
                        "لن نرسل شيئًا قبل التأكيد.",
                        view=ControlSourceConfirm(self.requester_id, interaction.guild.id,
                                                  self.source, snapshot),
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                if current_enabled == bool(enabled):
                    return await interaction.followup.send(
                        "ℹ️ المصدر مضبوط على الحالة المطلوبة؛ لم نغيّر شيئًا.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                if not await control_authorized(interaction, self.requester_id):
                    return await interaction.followup.send("🔒 انتهت الصلاحية.",
                                                           ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                await asyncio.to_thread(guild_content_settings.set_enabled, C.DB_FILE,
                                        interaction.guild.id, self.source, channel_id, enabled)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                log.exception("Owner source setting outcome unknown")
                return await interaction.followup.send(
                    "⚠️ تعذّر تأكيد الحفظ؛ راجع الحالة.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            return await interaction.followup.send(
                f"✅ المصدر `{self.source}`: {'مفعّل' if enabled else 'متوقف'}؛ "
                f"المفتاح العام {'مفعّل' if C.CONTENT_AUTOPUBLISH_ENABLED else 'متوقف'}. "
                "لم ننشر شيئًا الآن؛ يظل هناك مصدران مستقلان للتفعيل.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="▶️ تفعيل المصدر", style=discord.ButtonStyle.success)
        async def enable(self, interaction, button):
            await self.apply(interaction, True)

        @discord.ui.button(label="⏸️ إيقاف المصدر", style=discord.ButtonStyle.secondary)
        async def disable(self, interaction, button):
            await self.apply(interaction, False)


    class ControlFixPermissionsConfirm(_SafeView):
        """One-shot, guild-bound confirmation for a potentially partial Discord repair."""
        def __init__(self, requester_id, guild_id):
            super().__init__(timeout=90)
            self.requester_id = requester_id
            self.guild_id = guild_id
            self._started = False
            self._confirmation_lock = asyncio.Lock()

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="⚠️ تأكيد إصلاح الصلاحيات", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id, state_attr="_started")
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message(
                    "⚠️ التأكيد استُخدم أو انتهى.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            await interaction.response.defer(ephemeral=True, thinking=True)
            if self.is_finished() or not await control_authorized(interaction, self.requester_id):
                self.stop()
                return await interaction.followup.send(
                    "🔒 أُلغي التنفيذ لانتهاء الصلاحية.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            try:
                fixed, errors = await runtime.run_fixperms(interaction.guild)
            except Exception:  # A Discord operation may have partially succeeded.
                log.exception("Confirmed fixperms outcome uncertain")
                self.stop()
                return await interaction.followup.send(
                    "⚠️ تعذّر تأكيد النتيجة؛ قد تكون تغييرات جزئية حدثت. راجع Discord قبل أي إعادة.",
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await interaction.followup.send(
                f"🔒 نُفذ فحص الصلاحيات: {fixed} تعديل، {len(errors)} ملاحظات. "
                "قد تكون بعض التغييرات جزئية؛ راجع القنوات والسجلات.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id, state_attr="_started")
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message(
                    "⏳ بدأ التنفيذ أو انتهى التأكيد.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await interaction.response.send_message("تم الإلغاء.", ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none())


    class ControlNewsGameModal(_SafeModal, title="➕ إضافة أخبار Steam"):
        game_name = discord.ui.Label(text="اسم اللعبة", component=discord.ui.TextInput(min_length=1, max_length=80))
        app_id = discord.ui.Label(text="Steam App ID", component=discord.ui.TextInput(min_length=1, max_length=10))

        def __init__(self, requester_id, guild_id):
            super().__init__(timeout=120)
            self.requester_id, self.guild_id = requester_id, guild_id

        async def on_submit(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            text = str(self.app_id.component.value)
            if not text.isascii() or not text.isdigit() or text.startswith('0') or not 1 <= int(text) <= 2**32 - 1:
                return await interaction.response.send_message("❌ App ID غير صالح.", ephemeral=True,
                                                               allowed_mentions=discord.AllowedMentions.none())
            # إصلاح L23: التحقق من معرّف اللعبة ضد خريطة ألعاب الأخبار المعتمدة
            # (safe_source_fetch._NEWS_APPS عبر news_aliases_for_app) — أي رقم
            # غير معروف يُرفض برسالة عربية بدل قبوله ثم الفشل لاحقًا عند الجلب.
            if not safe_source_fetch.news_aliases_for_app(int(text)):
                return await interaction.response.send_message(
                    "❌ معرّف اللعبة مش ضمن ألعاب الأخبار المعتمدة — الإدارة تضيف الألعاب المدعومة فقط.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            matches = [ch for ch in interaction.guild.text_channels
                       if C.normalize_discord_name(ch.name) == C.normalize_discord_name(C.GAM_NEWS)]
            if (len(matches) != 1 or not isinstance(matches[0], discord.TextChannel)
                    or not guild_content_settings.can_send_embeds(interaction.guild, matches[0])):
                return await interaction.response.send_message(
                    "⚠️ قناة الأخبار غير متاحة أو ملتبسة.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            channel = matches[0]
            await interaction.response.defer(ephemeral=True, thinking=True)
            if not await control_authorized(interaction, self.requester_id):
                return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True,
                                                       allowed_mentions=discord.AllowedMentions.none())
            try:
                await asyncio.to_thread(dynamic_news_games.add, C.DB_FILE, self.guild_id, int(text),
                                        str(self.game_name.component.value), channel.id)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                log.warning("Dynamic news addition failed or is uncertain")
                return await interaction.followup.send(
                    "⚠️ لم يمكن تأكيد الحفظ؛ راجع التكرار والمخطط.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            await interaction.followup.send(
                "✅ أضيفت اللعبة متوقفة؛ فعّلها صراحة من الإدارة.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class ControlDynamicGameConfirm(_SafeView):
        """One-shot confirmation for a public news source or source deletion."""
        def __init__(self, requester_id, guild_id, app_id, action, expected):
            super().__init__(timeout=90)
            self.requester_id, self.guild_id, self.app_id = requester_id, guild_id, app_id
            self.action, self.expected = action, expected
            self.used = False
            self._confirmation_lock = asyncio.Lock()

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="⚠️ تأكيد الإجراء", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id)
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message(
                    "⚠️ استُخدم التأكيد بالفعل.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await ControlDynamicGameActions(
                self.requester_id, self.guild_id, self.app_id).apply(
                    interaction, self.action, confirmed=True, expected=self.expected)

        @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id)
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message(
                    "⚠️ انتهى التأكيد.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await interaction.response.send_message(
                "تم الإلغاء؛ لم نغيّر المصدر.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class ControlDynamicGameActions(_SafeView):
        def __init__(self, requester_id, guild_id, app_id):
            super().__init__(timeout=120)
            self.requester_id, self.guild_id, self.app_id = requester_id, guild_id, app_id

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        async def apply(self, interaction, action, *, confirmed=False, expected=None):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            if action not in ('enable', 'disable', 'delete'):
                return await interaction.response.send_message("❌ إجراء غير صالح.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                setting = await asyncio.to_thread(
                    dynamic_news_games.read, C.DB_FILE, self.guild_id, self.app_id)
                if setting is None:
                    raise ValueError('Missing game')
                _, channel_id, current_enabled = setting
                if expected is not None and setting != expected:
                    return await interaction.followup.send(
                        "⚠️ تغيّرت حالة المصدر منذ المعاينة؛ لم نغيّر شيئًا.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                channel = interaction.guild.get_channel(channel_id) if channel_id else None
                if action == 'enable' and (not isinstance(channel, discord.TextChannel)
                        or not guild_content_settings.can_send_embeds(interaction.guild, channel)):
                    return await interaction.followup.send(
                        "⚠️ قناة الأخبار غير متاحة.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                if action == 'enable' and not current_enabled and not confirmed:
                    return await interaction.followup.send(
                        f"⚠️ **تأكيد مستقل مطلوب** لتفعيل نشر أخبار `{self.app_id}` في <#{channel_id}>. "
                        "قد تُنشر رسائل عامة في دورات لاحقة؛ لن نرسل شيئًا قبل التأكيد.",
                        view=ControlDynamicGameConfirm(self.requester_id, self.guild_id,
                                                       self.app_id, action, setting),
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                if action == 'delete' and not confirmed:
                    return await interaction.followup.send(
                        f"⚠️ **تأكيد مستقل مطلوب** لحذف إعداد Steam App `{self.app_id}`. "
                        "هذا لا يحذف رسائل Discord أو سجلات outbox.",
                        view=ControlDynamicGameConfirm(self.requester_id, self.guild_id,
                                                       self.app_id, action, setting),
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                if action != 'delete' and bool(current_enabled) == (action == 'enable'):
                    return await interaction.followup.send(
                        "ℹ️ المصدر مضبوط على الحالة المطلوبة؛ لم نغيّر شيئًا.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                if not await control_authorized(interaction, self.requester_id):
                    return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True,
                                                           allowed_mentions=discord.AllowedMentions.none())
                if action == 'delete':
                    await asyncio.to_thread(
                        dynamic_news_games.delete, C.DB_FILE, self.guild_id, self.app_id, channel_id)
                else:
                    await asyncio.to_thread(
                        dynamic_news_games.set_enabled, C.DB_FILE, self.guild_id, self.app_id,
                        action == 'enable', channel_id)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                log.warning("Dynamic news change failed or is uncertain")
                return await interaction.followup.send(
                    "⚠️ تعذّر تأكيد التغيير؛ راجع الحالة.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            return await interaction.followup.send(
                f"✅ تم تغيير إعداد `{self.app_id}`؛ لم نرسل شيئًا الآن. "
                "قد يكون إرسال سابق جاريًا.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="▶️ تفعيل", style=discord.ButtonStyle.success)
        async def enable(self, interaction, button):
            await self.apply(interaction, 'enable')

        @discord.ui.button(label="⏸️ تعطيل", style=discord.ButtonStyle.secondary)
        async def disable(self, interaction, button):
            await self.apply(interaction, 'disable')

        @discord.ui.button(label="🗑️ حذف", style=discord.ButtonStyle.danger)
        async def delete(self, interaction, button):
            await self.apply(interaction, 'delete')


    class ControlDynamicGamesView(_SafeView):
        def __init__(self, requester_id, guild_id, rows):
            super().__init__(timeout=120)
            self.requester_id, self.guild_id = requester_id, guild_id
            options = [discord.SelectOption(label=f"{name[:70]} ({app_id})", value=str(app_id),
                                            description="مُفعّل" if enabled else "مُعطّل")
                       for app_id, name, _, enabled in rows]
            select = discord.ui.Select(placeholder="🎮 اختر لعبة", options=options)

            async def choose(interaction):
                if (getattr(interaction.guild, "id", None) != self.guild_id
                        or not await control_authorized(interaction, self.requester_id)):
                    return await deny_control(interaction)
                value = select.values[0]
                if not value.isascii() or not value.isdigit() or int(value) not in {row[0] for row in rows}:
                    return await interaction.response.send_message("❌ اختيار غير صالح.", ephemeral=True)
                await interaction.response.send_message(
                    f"🎮 اختر إجراء لـ Steam App `{value}`؛ الحذف لا يحذف رسائل Discord أو سجل outbox.",
                    view=ControlDynamicGameActions(self.requester_id, self.guild_id, int(value)), ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())

            select.callback = choose
            self.add_item(select)

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)


    class ControlDestinationConfirm(_SafeView):
        """One-shot guild-bound confirmation of an Epic channel change."""
        def __init__(self, requester_id, guild_id, channel_id, expected, source='epic-free'):
            super().__init__(timeout=90)
            self.requester_id, self.guild_id, self.channel_id, self.expected = requester_id, guild_id, channel_id, expected
            self.source = source
            self._started = False
            self._confirmation_lock = asyncio.Lock()

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="✅ تأكيد الوجهة", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id, state_attr="_started")
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message(
                    "⚠️ انتهى التأكيد.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            target = interaction.guild.get_channel(self.channel_id)
            if (self.is_finished() or not await control_authorized(interaction, self.requester_id)
                    or not isinstance(target, discord.TextChannel)
                    or not guild_content_settings.can_send_embeds(interaction.guild, target)):
                self.stop()
                return await interaction.followup.send("⚠️ الصلاحية أو القناة غير متاحة.",
                                                       ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            try:
                await asyncio.to_thread(guild_content_settings.configure_disabled_if_unchanged,
                                        C.DB_FILE, self.guild_id, self.source, self.channel_id, self.expected)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                self.stop()
                return await interaction.followup.send(
                    "⚠️ تعذّر تأكيد الحفظ أو تغيّرت الحالة؛ راجع الإعداد.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await interaction.followup.send("✅ حُفظت الوجهة والمصدر متوقف.",
                                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id, state_attr="_started")
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message("⏳ بدأ التنفيذ أو انتهى التأكيد.", ephemeral=True)
            self.stop()
            await interaction.response.send_message("تم الإلغاء.", ephemeral=True)


    _room_control_locks = WeakValueDictionary()

    class ControlRoomSettingsModal(_SafeModal, title="🎮 إعدادات الروم"):
        locked = discord.ui.Label(text="قفل: 1 / فتح: 0", component=discord.ui.TextInput(min_length=1, max_length=1))
        limit = discord.ui.Label(text="الحد 0 إلى 99", component=discord.ui.TextInput(min_length=1, max_length=2))

        def __init__(self, requester_id, guild_id, channel_id):
            super().__init__(timeout=120)
            self.requester_id, self.guild_id, self.channel_id = requester_id, guild_id, channel_id

        async def on_submit(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            locked, limit = str(self.locked.component.value), str(self.limit.component.value)
            if locked not in ('0', '1') or not limit.isascii() or not limit.isdigit() or not 0 <= int(limit) <= 99:
                return await interaction.response.send_message("❌ قيم غير صالحة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                expected = await asyncio.to_thread(room_control.read_controls, C.DB_FILE,
                                                   self.guild_id, self.channel_id)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                expected = None
            if not await control_authorized(interaction, self.requester_id):
                return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True)
            if expected is None or (expected[2] == 'solo' and (locked == '0' or int(limit) != 1)):
                return await interaction.followup.send("⚠️ الروم غير متاحة أو وضع السولو لا يسمح بالفتح.",
                                                       ephemeral=True)
            await interaction.followup.send(
                f"⚠️ <#{self.channel_id}>: قفل {expected[3]} → {locked}، حد {expected[4]} → {limit}. "
                "سيُستبدل جدول صلاحيات الروم بقواعدها القياسية وقد تُزال تخصيصات يدوية. "
                "قد ينجح Discord دون حفظ أو تكون النتيجة مجهولة؛ افحص قبل إعادة المحاولة. تأكيد مطلوب.",
                view=ControlRoomSettingsConfirm(self.requester_id, self.guild_id, self.channel_id,
                                                expected, locked == '1', int(limit)), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())


    class ControlRoomSettingsConfirm(_SafeView):
        def __init__(self, requester_id, guild_id, channel_id, expected, locked, limit):
            super().__init__(timeout=90)
            self.requester_id, self.guild_id, self.channel_id = requester_id, guild_id, channel_id
            self.expected, self.locked, self.limit = expected, locked, limit
            self._started = False
            self._confirmation_lock = asyncio.Lock()

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="✅ تأكيد إعدادات الروم", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id, state_attr="_started")
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message("⚠️ التأكيد انتهى.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            key = (self.guild_id, self.channel_id)
            lock = runtime_cache.get_or_create_lock(
                _room_control_locks, key, max_entries=128)
            try:
                async with lock:
                    channel = interaction.guild.get_channel(self.channel_id)
                    current = await asyncio.to_thread(room_control.read_controls, C.DB_FILE, *key)
                    if (self.is_finished() or not await control_authorized(interaction, self.requester_id)
                            or not isinstance(channel, discord.VoiceChannel)
                            or getattr(getattr(channel, 'guild', None), 'id', None) != self.guild_id
                            or not channel.permissions_for(interaction.guild.me).manage_channels
                            or current != self.expected):
                        self.stop()
                        return await interaction.followup.send("⚠️ تغيّرت الحالة أو الصلاحية؛ لم يبدأ التعديل.",
                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                    owner, _, mode, _, _, permitted, blocked = current
                    overwrites = runtime._gr_build_overwrites(interaction.guild, owner, mode, self.locked,
                        json.loads(permitted), json.loads(blocked), limit_n=self.limit, vc=channel)
                    await channel.edit(overwrites=overwrites, user_limit=self.limit,
                                       reason="owner confirmed room settings")
                    await asyncio.to_thread(room_control.set_controls, C.DB_FILE, *key,
                                            current, self.locked, self.limit)
            except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError, discord.HTTPException):
                log.warning("Room settings change failed or outcome uncertain", exc_info=True)
                self.stop()
                return await interaction.followup.send(
                    "⚠️ النتيجة غير مؤكدة: قد يكون Discord تغير ولم يُحفظ السجل؛ افحص الاثنين قبل إعادة المحاولة.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await interaction.followup.send("✅ تم طلب تعديل الروم وحفظ السجل؛ راجع أي تغييرات متزامنة.",
                                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id, state_attr="_started")
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message("⏳ بدأ التنفيذ أو انتهى التأكيد.", ephemeral=True)
            self.stop()
            await interaction.response.send_message("تم الإلغاء.", ephemeral=True)


    class ControlRoomPinConfirm(_SafeView):
        """Confirm one room's stored name-pinning flag, without changing Discord."""
        def __init__(self, requester_id, guild_id, channel_id, expected):
            super().__init__(timeout=90)
            self.requester_id, self.guild_id, self.channel_id, self.expected = requester_id, guild_id, channel_id, expected
            self._started = False
            self._confirmation_lock = asyncio.Lock()
            # إصلاح L23: رمز تفاعل يمنع الضغط المزدوج المتزامن على زر الإعدادات
            # أثناء فتح نافذة التعديل (interaction-token guard).
            self._settings_open_token = None

        @discord.ui.button(label="✅ تأكيد تغيير تثبيت الاسم", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id, state_attr="_started")
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message("⚠️ انتهى التأكيد.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            target = interaction.guild.get_channel(self.channel_id)
            if (self.is_finished() or not await control_authorized(interaction, self.requester_id)
                    or not isinstance(target, discord.VoiceChannel)
                    or getattr(getattr(target, 'guild', None), 'id', None) != self.guild_id):
                self.stop()
                return await interaction.followup.send("⚠️ الصلاحية أو الروم غير متاحة.",
                                                       ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            try:
                await asyncio.to_thread(room_control.set_pin, C.DB_FILE, self.guild_id, self.channel_id,
                                        self.expected, not bool(self.expected[2]))
            except (sqlite3.Error, OSError, ValueError, TypeError):
                self.stop()
                return await interaction.followup.send("⚠️ تعذّر تأكيد التغيير.",
                                                       ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await interaction.followup.send("✅ تم تعديل تثبيت الاسم في السجل فقط؛ لا تعديل Discord مباشر. "
                                            "قد تتغير الحالة بعملية متزامنة.", ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🔒 القفل والحد", style=discord.ButtonStyle.primary)
        async def settings(self, interaction, button):
            if (self._settings_open_token is not None
                    or self.is_finished() or self._started):
                return await interaction.response.send_message(
                    "⚠️ في نافذة إعداد مفتوحة بالفعل أو انتهت الصلاحية.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            async with self._confirmation_lock:
                if (self._settings_open_token is not None or self.is_finished() or self._started):
                    return await interaction.response.send_message(
                        "⚠️ في نافذة إعداد مفتوحة بالفعل أو انتهت الصلاحية.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                if (getattr(interaction.guild, 'id', None) != self.guild_id
                        or not await control_authorized(interaction, self.requester_id)):
                    return await deny_control(interaction)
                # نسجّل رمز التفاعل قبل الفتح؛ أي ضغطة تانية أثناء الجلسة تُتجاهل بأمان.
                self._settings_open_token = getattr(interaction, "token", None)
                await interaction.response.send_modal(ControlRoomSettingsModal(
                    self.requester_id, self.guild_id, self.channel_id))

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)


    class ControlStructureView(_SafeView):
        """Private channel/room tab; audits are read-only and cached or sampled."""
        def __init__(self, requester_id, guild_id):
            super().__init__(timeout=180)
            self.requester_id, self.guild_id = requester_id, guild_id
            self.source = 'epic-free'

        async def authorized(self, interaction):
            return (getattr(interaction.guild, "id", None) == self.guild_id
                    and await control_authorized(interaction, self.requester_id))

        async def interaction_check(self, interaction):
            if not await self.authorized(interaction):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="🏗️ معاينة الهيكل", style=discord.ButtonStyle.secondary, row=0)
        async def structure(self, interaction, button):
            if not await self.authorized(interaction):
                return await deny_control(interaction)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                findings = runtime.preview_server_structure(interaction.guild)
                text = f"🏗️ عناصر تحتاج مراجعة: {len(findings)}."
            except (AttributeError, TypeError, ValueError):
                text = "⚠️ المعاينة غير متاحة."
            await interaction.followup.send(text + " لا يتحقق هذا من كل الصلاحيات أو الترتيب.", ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🎮 تدقيق الغرف", style=discord.ButtonStyle.secondary, row=0)
        async def rooms(self, interaction, button):
            if not await self.authorized(interaction):
                return await deny_control(interaction)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                groups, unresolved, truncated, shared = await asyncio.to_thread(
                    game_room_identity.read_report, C.DB_FILE, self.guild_id, include_shared_channels=True)
                text = (f"🎮 مكررة: {len(groups)}، غير مصنفة: {len(unresolved)}، مراجع مشتركة: {len(shared)}. "
                        f"{'العينة مقطوعة. ' if truncated else ''}")
            except (sqlite3.Error, OSError, ValueError, TypeError):
                text = "⚠️ تدقيق الغرف غير متاح. "
            await interaction.followup.send(text + "من السجل فقط؛ لا يثبت حالة Discord ولا ينظف الغرف.",
                                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🔧 إصلاح الصلاحيات", style=discord.ButtonStyle.danger, row=0)
        async def fixperms(self, interaction, button):
            if not await self.authorized(interaction):
                return await deny_control(interaction)
            await interaction.response.send_message(
                "⚠️ قد يغيّر إصلاح الصلاحيات أسماء وصلاحيات عديدة، وقد ينجح جزئيًا. "
                "التأكيد مطلوب ولا توجد استعادة تلقائية.",
                view=ControlFixPermissionsConfirm(self.requester_id, self.guild_id), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="🎁 اختر قناة المصدر المحدد",
                           channel_types=[discord.ChannelType.text], row=1)
        async def choose_destination(self, interaction, select):
            if not await self.authorized(interaction):
                return await deny_control(interaction)
            target = interaction.guild.get_channel(select.values[0].id) if select.values else None
            if not isinstance(target, discord.TextChannel) or not guild_content_settings.can_send_embeds(interaction.guild, target):
                return await interaction.response.send_message("⚠️ القناة غير متاحة.", ephemeral=True)
            source = self.source
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                expected = await asyncio.to_thread(guild_content_settings.read, C.DB_FILE, self.guild_id, source)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                return await interaction.followup.send("⚠️ الإعداد غير متاح.", ephemeral=True)
            if not await self.authorized(interaction):
                return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True)
            await interaction.followup.send(
                f"⚠️ تعيين <#{target.id}> للمصدر `{source}` سيوقفه حتى تعيد تفعيله. "
                "لا ينتقل سجل الرسائل تلقائيًا؛ تأكيد مطلوب.",
                view=ControlDestinationConfirm(self.requester_id, self.guild_id, target.id, expected, source),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


        @discord.ui.button(label="🏗️ تفاصيل الهيكل", style=discord.ButtonStyle.secondary, row=4)
        async def structure_audit(self, interaction, button):
            if not await self.authorized(interaction):
                return await deny_control(interaction)
            await interaction.response.send_message("🔎 تأكيد معاينة الهيكل من الكاش.",
                view=ControlAuditConfirm(self.requester_id, self.guild_id, 'structure'), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🎮 تفاصيل الغرف", style=discord.ButtonStyle.secondary, row=4)
        async def rooms_audit(self, interaction, button):
            if not await self.authorized(interaction):
                return await deny_control(interaction)
            await interaction.response.send_message("🔎 تأكيد تدقيق الغرف.",
                view=ControlAuditConfirm(self.requester_id, self.guild_id, 'rooms'), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="📺 تفاصيل الصنّاع", style=discord.ButtonStyle.secondary, row=4)
        async def streamer_audit(self, interaction, button):
            if not await self.authorized(interaction):
                return await deny_control(interaction)
            await interaction.response.send_message("🔎 تأكيد تدقيق الصنّاع.",
                view=ControlAuditConfirm(self.requester_id, self.guild_id, 'streamers'), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.select(placeholder="📋 اختر مصدر الوجهة", row=2,
            options=[discord.SelectOption(label=source, value=source) for source in
                     sorted(guild_content_settings._ALLOWED_SOURCES - {'gamerpower'})])
        async def choose_source(self, interaction, select):
            if not await self.authorized(interaction):
                return await deny_control(interaction)
            source = select.values[0] if select.values else None
            if source not in guild_content_settings._ALLOWED_SOURCES - {'gamerpower'}:
                return await interaction.response.send_message("❌ مصدر غير صالح.", ephemeral=True)
            self.source = source
            await interaction.response.send_message(f"📋 المصدر `{source}`؛ اختر القناة الآن.",
                                                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="🎮 اختر روم لتثبيت الاسم",
                           channel_types=[discord.ChannelType.voice], row=3)
        async def choose_room(self, interaction, select):
            if not await self.authorized(interaction):
                return await deny_control(interaction)
            target = interaction.guild.get_channel(select.values[0].id) if select.values else None
            if not isinstance(target, discord.VoiceChannel):
                return await interaction.response.send_message("⚠️ الروم غير متاحة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                snapshot = await asyncio.to_thread(room_control.read_pin, C.DB_FILE, self.guild_id, target.id)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                snapshot = None
            if not await self.authorized(interaction):
                return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True)
            if snapshot is None:
                return await interaction.followup.send("⚠️ الروم غير مسجلة.", ephemeral=True)
            await interaction.followup.send(
                f"⚠️ {'إلغاء تثبيت' if snapshot[2] else 'تثبيت'} اسم <#{target.id}> في السجل فقط؛ "
                "تأكيد مطلوب، وقد تتغير الحالة بالتزامن.",
                view=ControlRoomPinConfirm(self.requester_id, self.guild_id, target.id, snapshot),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class ControlAuditConfirm(_SafeView):
        """Request-bound one-shot confirmation for bounded read-only audits."""
        def __init__(self, requester_id, guild_id, kind):
            super().__init__(timeout=90)
            if kind not in ('panels', 'streamers', 'rooms', 'structure'):
                raise ValueError('Invalid audit')
            self.requester_id, self.guild_id, self.kind = requester_id, guild_id, kind
            self._started = False
            self._confirmation_lock = asyncio.Lock()

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="✅ تأكيد المعاينة", style=discord.ButtonStyle.primary)
        async def confirm(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id, state_attr="_started")
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message("⚠️ انتهى التأكيد.", ephemeral=True)
            self.stop()
            if self.kind == 'panels':
                return await runtime.panel_audit_cmd.callback(interaction)
            if self.kind == 'streamers':
                return await runtime.streamer_audit_cmd.callback(interaction)
            if self.kind == 'rooms':
                return await runtime.game_room_audit_cmd.callback(interaction)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                findings = runtime.preview_server_structure(interaction.guild)
                labels = [f"• {discord.utils.escape_markdown(discord.utils.escape_mentions(str(kind)))}: "
                          f"{discord.utils.escape_markdown(discord.utils.escape_mentions(str(name)))[:80]} — {state}"
                          for kind, name, state in findings[:15]]
                text = f"🏗️ {len(findings)} عناصر للمراجعة من الكاش.\n" + "\n".join(labels)
                if len(findings) > 15:
                    text += "\n⚠️ القائمة مقطوعة."
            except (AttributeError, TypeError, ValueError):
                text = "⚠️ المعاينة غير متاحة."
            await interaction.followup.send(text + "\nلم نعدّل شيئًا؛ الكاش غير شامل.", ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id, state_attr="_started")
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message("⚠️ انتهى التأكيد.", ephemeral=True)
            self.stop()
            await interaction.response.send_message("تم الإلغاء.", ephemeral=True)


    class ControlShopConfirm(_SafeView):
        """Confirm a DB-only change; no Discord listing is created or edited."""
        def __init__(self, requester_id, guild_id, service_id, expected, values, enabled):
            super().__init__(timeout=90)
            self.requester_id, self.guild_id, self.service_id = requester_id, guild_id, service_id
            self.expected, self.values, self.enabled = expected, values, enabled
            self._started = False
            self._confirmation_lock = asyncio.Lock()

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="✅ تأكيد الحفظ", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id, state_attr="_started")
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message("⚠️ انتهى التأكيد.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            if self.is_finished() or not await control_authorized(interaction, self.requester_id):
                self.stop()
                return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True)
            try:
                if self.service_id is None:
                    sid = await asyncio.to_thread(shop_control.create, C.DB_FILE, self.guild_id, **self.values)
                else:
                    sid = self.service_id
                    await asyncio.to_thread(shop_control.update, C.DB_FILE, self.guild_id, sid, self.expected,
                                            **self.values, enabled=self.enabled)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                self.stop()
                return await interaction.followup.send(
                    "⚠️ لم يتأكد الحفظ أو الحالة تغيرت أو توجد صفقة جارية/مجهولة. "
                    "راجع السجل قبل المحاولة.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await interaction.followup.send(
                f"✅ حُفظت الخدمة `{sid}` في السجل؛ لم ننشر أو نحدّث بطاقة Discord. "
                "قد تبقى البطاقات القديمة بمعلومات مختلفة.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id, state_attr="_started")
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message("⏳ بدأ التنفيذ أو انتهى التأكيد.", ephemeral=True)
            self.stop()
            await interaction.response.send_message("تم الإلغاء.", ephemeral=True)


    class ControlShopCreateModal(_SafeModal, title="➕ إضافة خدمة"):
        seller = discord.ui.Label(text="معرف البائع", component=discord.ui.TextInput(min_length=1, max_length=19))
        service_title = discord.ui.Label(text="العنوان", component=discord.ui.TextInput(min_length=1, max_length=100))
        description = discord.ui.Label(text="الوصف", component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph, min_length=1, max_length=1000))
        price = discord.ui.Label(text="السعر", component=discord.ui.TextInput(min_length=1, max_length=100))
        contact = discord.ui.Label(text="التواصل", component=discord.ui.TextInput(min_length=1, max_length=100))

        def __init__(self, requester_id, guild_id):
            super().__init__(timeout=120)
            self.requester_id, self.guild_id = requester_id, guild_id

        async def on_submit(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            seller = str(self.seller.component.value)
            if not seller.isascii() or not seller.isdigit() or not 1 <= int(seller) <= 2**63 - 1:
                return await interaction.response.send_message("❌ معرف البائع غير صالح.", ephemeral=True)
            values = dict(seller_id=int(seller), title=str(self.service_title.component.value), description=str(self.description.component.value),
                          price=str(self.price.component.value), contact=str(self.contact.component.value))
            try:
                shop_control._values(**values)
            except ValueError:
                return await interaction.response.send_message("❌ بيانات غير صالحة.", ephemeral=True)
            safe_title = discord.utils.escape_markdown(discord.utils.escape_mentions(values['title']))
            await interaction.response.send_message(
                f"⚠️ إنشاء خدمة `{safe_title}` للبائع `{seller}`، معطلة وبلا بطاقة منشورة. تأكيد مطلوب.",
                view=ControlShopConfirm(self.requester_id, self.guild_id, None, None, values, False),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class ControlShopEditModal(_SafeModal, title="✏️ تعديل خدمة"):
        service = discord.ui.Label(text="معرف الخدمة", component=discord.ui.TextInput(min_length=1, max_length=19))
        service_title = discord.ui.Label(text="العنوان", component=discord.ui.TextInput(min_length=1, max_length=100))
        description = discord.ui.Label(text="الوصف", component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph, min_length=1, max_length=1000))
        price = discord.ui.Label(text="السعر", component=discord.ui.TextInput(min_length=1, max_length=100))
        contact = discord.ui.Label(text="التواصل", component=discord.ui.TextInput(min_length=1, max_length=100))

        def __init__(self, requester_id, guild_id):
            super().__init__(timeout=120)
            self.requester_id, self.guild_id = requester_id, guild_id

        async def on_submit(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            raw = str(self.service.component.value)
            if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= 2**63 - 1:
                return await interaction.response.send_message("❌ معرف غير صالح.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                snapshot = await asyncio.to_thread(shop_control.read, C.DB_FILE, self.guild_id, int(raw))
                if snapshot is None:
                    raise ValueError('Service missing')
                values = dict(seller_id=snapshot[0], title=str(self.service_title.component.value),
                              description=str(self.description.component.value), price=str(self.price.component.value),
                              contact=str(self.contact.component.value))
                shop_control._values(**values)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                return await interaction.followup.send("⚠️ الخدمة أو البيانات غير متاحة.",
                                                       ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if not await control_authorized(interaction, self.requester_id):
                return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True)
            safe_title = discord.utils.escape_markdown(discord.utils.escape_mentions(values['title']))
            await interaction.followup.send(
                f"⚠️ تعديل `{raw}` إلى `{safe_title}` في السجل فقط؛ البطاقة المنشورة لن تتحدث. تأكيد مطلوب.",
                view=ControlShopConfirm(self.requester_id, self.guild_id, int(raw), snapshot, values, bool(snapshot[7])),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class ControlShopStatusModal(_SafeModal, title="⏯️ حالة خدمة"):
        service = discord.ui.Label(text="معرف الخدمة", component=discord.ui.TextInput(min_length=1, max_length=19))
        status = discord.ui.Label(text="تفعيل 1 / تعطيل 0", component=discord.ui.TextInput(min_length=1, max_length=1))

        def __init__(self, requester_id, guild_id):
            super().__init__(timeout=120)
            self.requester_id, self.guild_id = requester_id, guild_id

        async def on_submit(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            raw, status = str(self.service.component.value), str(self.status.component.value)
            if (not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= 2**63 - 1
                    or status not in ('0', '1')):
                return await interaction.response.send_message("❌ قيم غير صالحة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                snapshot = await asyncio.to_thread(shop_control.read, C.DB_FILE, self.guild_id, int(raw))
                if snapshot is None:
                    raise ValueError('Service missing')
                values = dict(zip(('seller_id', 'title', 'description', 'price', 'contact'), snapshot[:5], strict=True))
                shop_control._values(**values)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                return await interaction.followup.send("⚠️ الخدمة غير متاحة.", ephemeral=True,
                                                       allowed_mentions=discord.AllowedMentions.none())
            if not await control_authorized(interaction, self.requester_id):
                return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True)
            await interaction.followup.send(
                f"⚠️ {'تفعيل' if status == '1' else 'تعطيل'} الخدمة `{raw}`؛ الصفقة الجارية تمنع التغيير. "
                "لا تُعدل البطاقة المنشورة. تأكيد مطلوب.",
                view=ControlShopConfirm(self.requester_id, self.guild_id, int(raw), snapshot, values, status == '1'),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class ControlShopView(_SafeView):
        def __init__(self, requester_id, guild_id):
            super().__init__(timeout=180)
            self.requester_id, self.guild_id = requester_id, guild_id

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        async def open_modal(self, interaction, cls):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            await interaction.response.send_modal(cls(self.requester_id, self.guild_id))

        @discord.ui.button(label="➕ إضافة خدمة", style=discord.ButtonStyle.success)
        async def add(self, interaction, button):
            await self.open_modal(interaction, ControlShopCreateModal)

        @discord.ui.button(label="✏️ تعديل خدمة", style=discord.ButtonStyle.primary)
        async def edit(self, interaction, button):
            await self.open_modal(interaction, ControlShopEditModal)

        @discord.ui.button(label="⏯️ تفعيل / تعطيل", style=discord.ButtonStyle.secondary)
        async def status(self, interaction, button):
            await self.open_modal(interaction, ControlShopStatusModal)


    class ControlAuditView(_SafeView):
        """Read-only panel and streamer reviews, with explicit confirmation."""
        def __init__(self, requester_id, guild_id):
            super().__init__(timeout=180)
            self.requester_id, self.guild_id = requester_id, guild_id

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        async def request_audit(self, interaction, kind):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            await interaction.response.send_message(
                "🔎 معاينة محدودة للقراءة فقط؛ النتائج قد تكون غير شاملة. تأكيد مطلوب.",
                view=ControlAuditConfirm(self.requester_id, self.guild_id, kind), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🛒 خدمات المتجر", style=discord.ButtonStyle.primary)
        async def shop(self, interaction, button):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            await interaction.response.send_message(
                "🛒 إدارة السجل فقط؛ الإضافة معطلة ولا تنشر بطاقة. يتطلب الترحيل اليدوي المقترح.",
                view=ControlShopView(self.requester_id, self.guild_id), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🖼️ تدقيق الألواح", style=discord.ButtonStyle.secondary)
        async def panels(self, interaction, button):
            await self.request_audit(interaction, 'panels')

        @discord.ui.button(label="📺 تدقيق الستريمرز", style=discord.ButtonStyle.secondary)
        async def streamers(self, interaction, button):
            await self.request_audit(interaction, 'streamers')

        @discord.ui.button(label="📺 قائمة الستريمرز", style=discord.ButtonStyle.secondary)
        async def streamer_list(self, interaction, button):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                creators, _, truncated = await asyncio.to_thread(runtime.streamer_audit.snapshot, C.DB_FILE,
                                                                 self.guild_id, creator_limit=40)
                ids = [str(row[0]) for row in creators if type(row[0]) is int and row[0] > 0]
                text = "📺 معرّفات الصنّاع المسجلين: " + (", ".join(ids) if ids else "لا يوجد")
                if truncated:
                    text += "\n⚠️ العينة مقطوعة."
            except (sqlite3.Error, OSError, ValueError, TypeError):
                text = "⚠️ القائمة غير متاحة."
            if not await control_authorized(interaction, self.requester_id):
                return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True,
                                                       allowed_mentions=discord.AllowedMentions.none())
            await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class ControlReconcileConfirm(_SafeView):
        def __init__(self, requester_id, guild_id, kind, key, snapshot, action, message_id, reason, evidence):
            super().__init__(timeout=90)
            self.requester_id, self.guild_id, self.kind, self.key = requester_id, guild_id, kind, key
            self.snapshot, self.action, self.message_id = snapshot, action, message_id
            self.reason, self.evidence, self._started = reason, evidence, False
            self._confirmation_lock = asyncio.Lock()

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="⚠️ أؤكد الدليل وتوقف العمليات", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id, state_attr="_started")
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message("⚠️ التأكيد انتهى.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            if self.is_finished() or not await control_authorized(interaction, self.requester_id):
                self.stop()
                return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True)
            try:
                if self.kind == 'ticket_lifecycle':
                    # إصلاح I11: المسار المدعوم للسكيما غير المعدّلة — جدول التدقيق الموسّع
                    # لا يقبل ticket_lifecycle (CHECK في phase13)، والتوثيق عبر رسالة النجاح أدناه
                    # حسب تصميم db/admin_reconciliation.py نفسه.
                    await asyncio.to_thread(ticket_lifecycle.settle_stuck, C.DB_FILE, self.guild_id,
                                            self.key[0], self.requester_id, self.action)
                else:
                    await asyncio.to_thread(admin_reconciliation.settle, C.DB_FILE, self.guild_id, self.requester_id,
                                            self.kind, self.key, self.snapshot, self.action, self.reason, self.evidence,
                                            message_id=self.message_id)
            except ticket_lifecycle.TicketLifecycleConflict:
                self.stop()
                return await interaction.followup.send(
                    "⚠️ تسوية التذكرة مرفوضة — السجل غير عالق فعلاً أو محاولة الإغلاق أحدث من 15 دقيقة؛ "
                    "افحص القناة الحقيقية قبل إعادة المحاولة.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            except (sqlite3.Error, OSError, ValueError, TypeError):
                self.stop()
                return await interaction.followup.send(
                    "⚠️ لم تتأكد التسوية أو تغيّر السجل؛ افحص التدقيق قبل إعادة المحاولة.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            if self.kind == 'ticket_lifecycle':
                await interaction.followup.send(
                    "✅ قُرر حل التذكرة ذريًا (BEGIN IMMEDIATE) عبر مسار تسوية التذاكر؛ لم يُرسل Discord شيئًا. "
                    "جدول التدقيق الموسّع لا يقبل نوع ticket_lifecycle في سكيما phase13 الحالية — سجّل القرار "
                    "والسبب والدليل في قناة العمليات.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            else:
                await interaction.followup.send("✅ سُجل القرار والتدقيق ذريًا في SQLite؛ لم يُرسل Discord شيئًا. "
                                                "لا يثبت ذلك صحة الدليل أو عدم وجود عملية جارية.", ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id, state_attr="_started")
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message("⏳ بدأ التنفيذ أو انتهى التأكيد.", ephemeral=True)
            self.stop()
            await interaction.response.send_message("تم الإلغاء.", ephemeral=True)


    class ControlReconcileModal(_SafeModal, title="⚠️ تسوية يدوية"):
        identity = discord.ui.Label(text="نوع السجل ومعرّفه: جزء1|جزء2", component=discord.ui.TextInput(min_length=3, max_length=245))
        action = discord.ui.Label(text="confirm ID / fail / release", component=discord.ui.TextInput(min_length=4, max_length=30))
        reason = discord.ui.Label(text="سبب القرار", component=discord.ui.TextInput(
            min_length=3, max_length=500, style=discord.TextStyle.paragraph))
        evidence = discord.ui.Label(text="معرّف الدليل", component=discord.ui.TextInput(min_length=3, max_length=300))
        attestation = discord.ui.Label(text="اكتب STOPPED بعد إيقاف وفحص العمال", component=discord.ui.TextInput(min_length=7, max_length=7))

        def __init__(self, requester_id, guild_id, kind):
            super().__init__(timeout=180)
            self.requester_id, self.guild_id, self.kind = requester_id, guild_id, kind
            # إصلاح I11: مسار التذاكر العالقة — تلميحات إدخال خاصة بالنوع.
            # [إصلاح I23] الترحيل إلى discord.ui.Label: الحقول عبر .component.
            if kind == 'ticket_lifecycle':
                self.identity.component.placeholder = "channel_id|support أو streamer أو princess أو appeal أو deal"
                self.action.component.placeholder = "closed / open"

        async def on_submit(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            parts = str(self.identity.component.value).split('|', 1)
            command = str(self.action.component.value).split()
            reason, evidence = str(self.reason.component.value).strip(), str(self.evidence.component.value).strip()
            try:
                if len(parts) != 2 or str(self.attestation.component.value) != 'STOPPED' or not command or len(command) > 2:
                    raise ValueError('Invalid input')
                if self.kind == 'shop':
                    if not parts[0].isascii() or not parts[0].isdigit():
                        raise ValueError('Invalid ID')
                    key = (int(parts[0]), parts[1])
                elif self.kind == 'ticket_lifecycle':
                    if not parts[0].isascii() or not parts[0].isdigit():
                        raise ValueError('Invalid ID')
                    if parts[1] not in admin_reconciliation._TICKET_KINDS:
                        raise ValueError('Invalid ticket kind')
                    key = (int(parts[0]), parts[1])
                else:
                    key = (parts[0], parts[1])
                action = command[0]
                if self.kind == 'ticket_lifecycle':
                    # إصلاح I11: أكشنات مسار التذاكر عبر settle_stuck (إغلاق مؤكد / إعادة فتح).
                    if len(command) != 1 or action not in ('closed', 'open'):
                        raise ValueError('Invalid action')
                    message_id = None
                elif action == 'confirm':
                    if len(command) != 2 or not command[1].isascii() or not command[1].isdigit():
                        raise ValueError('Message ID required')
                    message_id = int(command[1])
                elif len(command) == 1 and action in ('fail', 'release'):
                    message_id = None
                else:
                    raise ValueError('Invalid action')
                if self.kind != 'ticket_lifecycle' and action not in (
                        {'confirm', 'fail'} if self.kind in ('mvp', 'outbox') else {'release'}):
                    raise ValueError('Action mismatch')
                admin_reconciliation._key(self.kind, key)
                admin_reconciliation._text(reason, 500)
                admin_reconciliation._text(evidence, 300)
                if message_id is not None:
                    admin_reconciliation._id(message_id)
            except (ValueError, TypeError):
                return await interaction.response.send_message("❌ بيانات غير صالحة.", ephemeral=True)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                snapshot = await asyncio.to_thread(admin_reconciliation.read, C.DB_FILE, self.guild_id, self.kind, key)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                snapshot = None
            if not await control_authorized(interaction, self.requester_id):
                return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True)
            if snapshot is None:
                return await interaction.followup.send("⚠️ السجل غير موجود أو غير متاح.", ephemeral=True)
            safe_key = discord.utils.escape_markdown(discord.utils.escape_mentions(str(key)))[:300]
            safe_evidence = discord.utils.escape_markdown(discord.utils.escape_mentions(evidence))[:300]
            safe_reason = discord.utils.escape_markdown(discord.utils.escape_mentions(reason))[:500]
            safe_snapshot = discord.utils.escape_markdown(discord.utils.escape_mentions(str(snapshot)))[:450]
            msg_part = "" if message_id is None else f" — رسالة `{message_id}`"
            semantics = ("MVP يغلق دون مكافأة تلقائية؛ فشل المحتوى يبقى محجوزًا؛ تحرير المتجر يسمح بطلب جديد لاحقًا."
                         if self.kind != 'ticket_lifecycle' else
                         "تذكرة: `closed` تؤكد أن قناة التذكرة حُذفت فعلاً (لا يتحقق من ذلك بنفسه)؛ "
                         "`open` يرجعها مفتوحة إذا ما زالت موجودة. السجل العالق قابل للتسوية بعد 15 دقيقة من محاولة الإغلاق.")
            await interaction.followup.send(
                f"⚠️ `{self.kind}` {safe_key} — `{action}`{msg_part}\n"
                f"الحالة: {safe_snapshot}\nالسبب: {safe_reason}\nالدليل: {safe_evidence}.\n"
                "أنت تؤكد توقف كل العمال وعدم وجود طلب شبكة جارٍ وأن الدليل مستقل وكافٍ. "
                "انتهاء المهلة أو غياب الكاش ليس دليلاً؛ القرار لا يتحقق من Discord. "
                f"{semantics}",
                view=ControlReconcileConfirm(self.requester_id, self.guild_id, self.kind, key, snapshot,
                                             action, message_id, reason, evidence), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())


    class ControlReconcileView(_SafeView):
        def __init__(self, requester_id, guild_id):
            super().__init__(timeout=180)
            self.requester_id, self.guild_id = requester_id, guild_id

        async def authorized(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return True

        async def interaction_check(self, interaction):
            return await self.authorized(interaction) and await super().interaction_check(interaction)

        async def open_modal(self, interaction, kind):
            if await self.authorized(interaction):
                await interaction.response.send_modal(ControlReconcileModal(self.requester_id, self.guild_id, kind))

        @discord.ui.button(label="⭐ MVP", style=discord.ButtonStyle.danger)
        async def mvp(self, interaction, button):
            await self.open_modal(interaction, 'mvp')

        @discord.ui.button(label="📰 المحتوى", style=discord.ButtonStyle.danger)
        async def outbox(self, interaction, button):
            await self.open_modal(interaction, 'outbox')

        @discord.ui.button(label="🛒 المتجر", style=discord.ButtonStyle.danger)
        async def shop(self, interaction, button):
            await self.open_modal(interaction, 'shop')

        @discord.ui.button(label="🎫 التذاكر", style=discord.ButtonStyle.danger)
        async def tickets(self, interaction, button):
            # إصلاح I11: تسوية سجلات التذاكر العالقة ('closing'/'unknown') عبر المسار المدعوم.
            await self.open_modal(interaction, 'ticket_lifecycle')

        @discord.ui.button(label="📋 قائمة محدودة", style=discord.ButtonStyle.secondary)
        async def pending(self, interaction, button):
            if not await self.authorized(interaction):
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                groups = await asyncio.to_thread(admin_reconciliation.pending, C.DB_FILE, self.guild_id, 5)
                lines = ["📋 عينة محدودة من السجل؛ لا تثبت حالة Discord أو توقف العمليات."]
                for kind, (rows, truncated) in zip(('mvp', 'outbox', 'shop'), groups, strict=True):
                    lines.append(f"**{kind}** {'(مقطوعة)' if truncated else ''}")
                    for row in rows:
                        first, second = str(row[0]), str(row[1])
                        safe = discord.utils.escape_markdown(discord.utils.escape_mentions(f'{first}|{second}'))
                        if len('\n'.join(lines)) + len(safe) > 1600:
                            lines.append("⚠️ باقي العينة غير معروض.")
                            break
                        lines.append(f"• `{safe}`")
                # إصلاح I11: إظهار سجلات التذاكر العالقة في العينة (قراءة فقط).
                t_rows, t_truncated = await asyncio.to_thread(
                    admin_reconciliation.pending_tickets, C.DB_FILE, self.guild_id, 5)
                lines.append(f"**tickets** {'(مقطوعة)' if t_truncated else ''}")
                for row in t_rows:
                    safe = discord.utils.escape_markdown(discord.utils.escape_mentions(
                        f"{row[0]}|{row[1]} — {row[2]}"))
                    if len('\n'.join(lines)) + len(safe) > 1600:
                        lines.append("⚠️ باقي العينة غير معروض.")
                        break
                    lines.append(f"• `{safe}`")
                text = '\n'.join(lines)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                text = "⚠️ السجل غير متاح."
            if not await control_authorized(interaction, self.requester_id):
                return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True)
            await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


        @discord.ui.button(label="🧾 سجل التسويات", style=discord.ButtonStyle.secondary)
        async def history(self, interaction, button):
            if not await self.authorized(interaction):
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                rows, truncated = await asyncio.to_thread(admin_reconciliation.recent, C.DB_FILE, self.guild_id, 5)
                lines = ["🧾 قرارات محفوظة فقط، وليست إثباتًا مستقلاً للدليل أو لحالة Discord."]
                for seq, actor, kind, key, attempt, action, message, reason, evidence, timestamp in rows:
                    esc = lambda value: discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)))  # noqa: E731
                    line = (f"• #{seq} `{esc(kind)}` {esc(key)} — الإجراء `{esc(action)}` — المنفّذ `{actor}` — "
                            f"المحاولة `{esc(attempt)}` — الرسالة `{message}` — الوقت `{timestamp}`\n"
                            f"  السبب: {esc(reason)} • الدليل: {esc(evidence)}")
                    if len('\n'.join(lines)) + len(line) > 1750:
                        truncated = True
                        break
                    lines.append(line)
                if not rows:
                    lines.append("لا قرارات مسجلة.")
                if truncated:
                    lines.append("⚠️ النتائج مقطوعة.")
                text = '\n'.join(lines)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                text = "⚠️ سجل التسويات غير متاح."
            if not await control_authorized(interaction, self.requester_id):
                return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True)
            await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class ControlHealthView(_SafeView):
        """Single navigation surface for runtime, schema and unresolved ledgers."""
        def __init__(self, requester_id, guild_id):
            super().__init__(timeout=180)
            self.requester_id, self.guild_id = requester_id, guild_id

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        async def allowed(self, interaction):
            if (getattr(interaction.guild, 'id', None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return True

        @discord.ui.button(label="⚠️ تسوية يدوية", style=discord.ButtonStyle.danger)
        async def reconcile(self, interaction, button):
            if await self.allowed(interaction):
                await interaction.response.send_message(
                    "⚠️ التسوية لا تفحص Discord. أوقف جميع العمال وتحقق من دليل مستقل قبل المتابعة.",
                    view=ControlReconcileView(self.requester_id, self.guild_id), ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="💚 صحة البوت", style=discord.ButtonStyle.secondary)
        async def health(self, interaction, button):
            if await self.allowed(interaction):
                await runtime.health_cmd.callback(interaction)

        @discord.ui.button(label="🗃️ جاهزية الترحيل", style=discord.ButtonStyle.secondary)
        async def schema(self, interaction, button):
            if await self.allowed(interaction):
                await runtime.update_cmd.callback(interaction, 'preview_schema')

        @discord.ui.button(label="⭐ معاينة MVP", style=discord.ButtonStyle.secondary)
        async def mvp(self, interaction, button):
            if await self.allowed(interaction):
                await runtime.update_cmd.callback(interaction, 'preview_mvp')

        @discord.ui.button(label="📋 معاينة المحتوى", style=discord.ButtonStyle.secondary)
        async def outbox(self, interaction, button):
            if await self.allowed(interaction):
                await OwnerControlView(self.requester_id).outbox_status.callback(interaction)

        @discord.ui.button(label="🎮 حالة تنظيف الغرف", style=discord.ButtonStyle.secondary)
        async def room_cleanup(self, interaction, button):
            if not await self.allowed(interaction):
                return
            try:
                status = runtime.room_cleanup_status()
                text = _room_cleanup_status_text(status)
            except (AttributeError, TypeError, ValueError, RuntimeError):
                status = None
                text = "⚠️ حالة مهام تنظيف الغرف غير متاحة؛ لم نغيّر شيئًا."
            if status is None:
                return await interaction.response.send_message(
                    text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            await interaction.response.send_message(
                text + "\n\nزر الإيقاف يوقف المهام لهذه العملية فقط. قد تستمر عملية Discord بدأت بالفعل؛ "
                "النية المجهولة تبقى محجوزة ولا يُفك قيد المالك بالتخمين.",
                view=ControlRoomCleanupStopView(self.requester_id, self.guild_id),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    def _room_cleanup_status_text(status):
        states = {name: "running" if status.get(key) else "stopped" for name, key in (
            ("TempVoice", "temp_voice_running"), ("SmartRooms", "smart_running"),
            ("GameRooms", "fast_running"), ("GuardedCleanup", "guarded_running"))}
        run_txt = {"running": "يعمل", "stopped": "متوقف"}
        return (
            "🎮 **حالة تنظيف الغرف**\n"
            f"TempVoice: **{run_txt[states['TempVoice']]}**؛ SmartRooms: **{run_txt[states['SmartRooms']]}**؛ "
            f"GameRooms: **{run_txt[states['GameRooms']]}** (الإعداد القديم: {'مُفعّل' if status.get('fast_enabled') else 'متوقف'})؛ "
            f"GuardedCleanup: **{run_txt[states['GuardedCleanup']]}** "
            f"(مُفعّل: {'نعم' if status.get('guarded_enabled') else 'لا'}).\n"
            f"مهلة الغرفة الفارغة: {status.get('empty_grace_seconds')}ث؛ "
            f"مدة عدم الانضمام: {status.get('never_joined_seconds')}ث؛ "
            f"مهلة مراقبة GuardedCleanup: {status.get('guarded_grace_seconds')}ث.\n"
            "الحالة من مهام العملية الحالية، وليست إثباتًا لحالة Discord."
        )


    class ControlRoomCleanupStopView(_SafeView):
        """Explicit, request-bound stop control for the two game-room cleanup loops."""
        def __init__(self, requester_id, guild_id):
            super().__init__(timeout=90)
            self.requester_id, self.guild_id = requester_id, guild_id
            self.used = False
            self._confirmation_lock = asyncio.Lock()

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="⏸️ إيقاف مهام التنظيف لهذه العملية", style=discord.ButtonStyle.danger)
        async def confirm_stop(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id)
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message(
                    "⚠️ استُخدم هذا الإجراء بالفعل.", ephemeral=True)
            super().stop()
            await interaction.response.defer(ephemeral=True, thinking=True)
            C.GAME_ROOM_CLEANUP_ENABLED = False
            try:
                result = await runtime.stop_room_cleanup_tasks()
                status = result["status"]
                requested = ", ".join(result["requested"]) or "none (already stopped)"
                text = _room_cleanup_status_text(status)
            except (AttributeError, KeyError, TypeError, ValueError, RuntimeError):
                log.exception("Could not stop game-room cleanup loops")
                return await interaction.followup.send(
                    "⚠️ تعذّر تأكيد إيقاف المهام؛ افحص `/health` قبل أي إجراء. "
                    "لم نغيّر سجلات الغرف.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            await interaction.followup.send(
                f"⏸️ طُلب إيقاف: `{requested}` لهذه العملية.\n{text}\n"
                "الإيقاف مؤقت حتى إعادة تشغيل البوت؛ ضبط البيئة قد يشغّل المهمة مجددًا. "
                "أي حذف Discord بدأ بالفعل قد يكتمل، وسجل الحجز لا يُفرج عنه إلا بتأكيد الحذف.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id)
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message(
                    "⚠️ انتهى التأكيد أو بدأ الإيقاف.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            super().stop()
            await interaction.response.send_message(
                "لم نوقف المهام ولم نغيّر شيئًا.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())


    def _control_state_icon(state):
        return {"ON": "🟢", "OFF": "⚪", "BLOCKED": "⛔",
                "NEEDS MIGRATION": "🧱", "UNKNOWN": "❔"}.get(state, "❔")


    def _control_detail_embed(spec, snapshot):
        embed = discord.Embed(
            title=f"{_control_state_icon(snapshot['state'])} {spec['title']}",
            description=spec["description"], color=0x2ECC71 if snapshot["state"] == "ON" else 0xE67E22)
        embed.add_field(name="الحالة", value=f"`{snapshot['state']}`", inline=True)
        embed.add_field(name="الوضع الفعلي", value=snapshot["reason"][:1000], inline=False)
        embed.add_field(name="آخر نتيجة", value=snapshot["last_result"][:1000], inline=False)
        embed.set_footer(text="التحكم مؤقت للعملية الحالية؛ إعادة التشغيل تعود لإعدادات الاستضافة. لا تُعرض أسرار.")
        return embed


    # إصلاح H26: حدود ديسكورد الصارمة للصفحة الواحدة — قيمة الحقل 1024، عدد الحقول 25،
    # ومجموع المحتوى 6000 حرف. فئة Operations بها 14 خدمة فتُقسَّم لعدة صفحات followup.
    _CONTROL_EMBED_FIELD_VALUE_LIMIT = 1024
    _CONTROL_EMBED_FIELD_COUNT_LIMIT = 25
    _CONTROL_EMBED_TOTAL_LIMIT = 6000
    _CONTROL_EMBED_PAGE_OVERHEAD = 220   # هامش للعنوان والوصف والفوتر والمفاتيح

    def _control_category_pages(category, specs, snapshots):
        """يبني صفحات embed محدودة بحدود ديسكورد (≤25 حقلًا و≤6000 حرف للصفحة)."""
        _key, title, description = category
        pages = []
        embed = None
        total = 0
        fields = 0
        for spec, snapshot in zip(specs, snapshots, strict=True):
            value = (f"**الحالة:** `{snapshot['state']}`\n{spec['description']}\n"
                     f"{snapshot['reason'][:360]}\n**آخر نتيجة:** {snapshot['last_result'][:220]}")
            name = f"{_control_state_icon(snapshot['state'])} {spec['title']}"
            value = value[:_CONTROL_EMBED_FIELD_VALUE_LIMIT]
            if (embed is None or fields >= _CONTROL_EMBED_FIELD_COUNT_LIMIT
                    or total + len(name) + len(value) > _CONTROL_EMBED_TOTAL_LIMIT):
                if embed is not None:
                    pages.append(embed)
                embed = discord.Embed(title=f"🧭 {title}", description=description, color=0x34495E)
                total = len(f"🧭 {title}") + len(description) + _CONTROL_EMBED_PAGE_OVERHEAD
                fields = 0
            embed.add_field(name=name, value=value, inline=False)
            total += len(name) + len(value)
            fields += 1
        if embed is not None:
            pages.append(embed)
        for index, page in enumerate(pages, start=1):
            page.set_footer(text=(f"📄 صفحة {index}/{len(pages)} — اختر خدمة لعرض التفاصيل والتحكم المتاح. "
                                  "الحالة تخص العملية الحالية؛ لا تُعرض أسرار."))
        return pages


    async def _send_control_category(interaction, requester_id, guild_id, category_key):
        if (getattr(interaction.guild, "id", None) != guild_id
                or not await control_authorized(interaction, requester_id)):
            return await deny_control(interaction)
        category = _CONTROL_CATEGORY_BY_KEY.get(category_key)
        if category is None:
            return await interaction.response.send_message("❌ فئة غير صالحة.", ephemeral=True)
        schema = await _read_control_schema()
        specs = [spec for spec in _CONTROL_SERVICES if spec["category"] == category_key]
        snapshots = [_service_snapshot(spec, interaction.guild, schema) for spec in specs]
        view = ControlServiceCategoryView(requester_id, guild_id, category_key, specs, snapshots)
        pages = _control_category_pages(category, specs, snapshots)
        await interaction.response.send_message(
            embed=pages[0], view=view, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())
        # إصلاح H26: الصفحات التالية تُرسل كـ followup — أول صفحة فقط عبر المسار العادي.
        for extra_page in pages[1:]:
            try:
                await interaction.followup.send(embed=extra_page, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())
            except (discord.HTTPException, OSError, ValueError) as exc:
                log.exception("Failed to send control category extra page for %s", category_key)
                try:
                    await interaction.followup.send(
                        "⚠️ تعذّر إرسال صفحة إضافية من لوحة الخدمات "
                        f"({C.error_label(exc)}).",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                except (discord.HTTPException, OSError, ValueError):
                    log.exception("Control category pagination notice also failed")
                break


    async def _send_control_detail(interaction, requester_id, guild_id, service_key):
        if (getattr(interaction.guild, "id", None) != guild_id
                or not await control_authorized(interaction, requester_id)):
            return await deny_control(interaction)
        spec = _CONTROL_SERVICE_BY_KEY.get(service_key)
        if spec is None:
            return await interaction.response.send_message("❌ خدمة غير صالحة.", ephemeral=True)
        schema = await _read_control_schema()
        snapshot = _service_snapshot(spec, interaction.guild, schema)
        view = ControlServiceDetailView(requester_id, guild_id, service_key, snapshot)
        await interaction.response.send_message(
            embed=_control_detail_embed(spec, snapshot), view=view, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())


    async def _request_control_action(interaction, requester_id, guild_id, service_key,
                                      enabled, *, expected=None, confirmed=False):
        if (getattr(interaction.guild, "id", None) != guild_id
                or not await control_authorized(interaction, requester_id)):
            return await deny_control(interaction)
        spec = _CONTROL_SERVICE_BY_KEY.get(service_key)
        if spec is None:
            return await interaction.response.send_message("❌ خدمة غير صالحة.", ephemeral=True)
        schema = await _read_control_schema()
        snapshot = _service_snapshot(spec, interaction.guild, schema)
        if expected is not None and _control_signature(snapshot) != expected:
            return await interaction.response.send_message(
                "⚠️ تغيّرت حالة الخدمة منذ المعاينة؛ حدّث الصفحة قبل المحاولة. لم يتغير شيء.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        error = _control_action_error(spec, snapshot, enabled)
        if error:
            return await interaction.response.send_message(
                f"⛔ لم يتغير شيء.\n{error}", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        needs_confirmation = bool(spec.get("confirm_enable" if enabled else "confirm_disable"))
        if needs_confirmation and not confirmed:
            action = "تشغيل" if enabled else "إيقاف"
            risk = spec.get("risk", "قد يؤثر هذا الإجراء في الخدمة أو عملية جارية.")
            note = ("سيشمل كل السيرفرات التي تستخدم هذه العملية." if spec.get("flag") else
                    "سيؤثر في العملية الحالية فقط.")
            return await interaction.response.send_message(
                f"⚠️ تأكيد مستقل مطلوب لـ **{action} {spec['title']}**.\n{risk}\n{note}\n"
                "اضغط تأكيدًا واحدًا بعد مراجعة الأثر؛ لن نغيّر .env أو قاعدة البيانات.",
                view=ControlServiceActionConfirm(requester_id, guild_id, service_key, enabled,
                                                 _control_signature(snapshot)),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        await interaction.response.defer(ephemeral=True, thinking=True)
        if (getattr(interaction.guild, "id", None) != guild_id
                or not await control_authorized(interaction, requester_id)):
            return await interaction.followup.send(
                "🔒 انتهت الصلاحية قبل التغيير.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        schema = await _read_control_schema()
        fresh = _service_snapshot(spec, interaction.guild, schema)
        if expected is not None and _control_signature(fresh) != expected:
            return await interaction.followup.send(
                "⚠️ تغيّرت حالة الخدمة قبل التنفيذ؛ لم نغيّر شيئًا. حدّث الصفحة.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        error = _control_action_error(spec, fresh, enabled)
        if error:
            return await interaction.followup.send(
                f"⛔ لم يتغير شيء.\n{error}", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        try:
            result = await _apply_control_action(spec, enabled)
        except Exception:
            log.exception("Owner service control outcome is uncertain for %s", service_key)
            return await interaction.followup.send(
                "⚠️ لم يتأكد تطبيق الإجراء؛ افحص `/health` وحالة الخدمة قبل إعادة المحاولة. "
                "لم نعد المحاولة تلقائيًا.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        state = "تشغيل" if enabled else "إيقاف"
        await interaction.followup.send(
            f"✅ طُلب {state} **{spec['title']}**. {result}\n"
            "إذا كانت دورة شبكة قد بدأت، فقد تكتمل أو تحتاج مراجعة سجلها؛ حدّث لوحة الخدمات للتحقق.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    class ControlServiceCategoriesView(_SafeView):
        """Entry point for all six owner-only service pages."""
        def __init__(self, requester_id, guild_id):
            super().__init__(timeout=180)
            self.requester_id, self.guild_id = requester_id, guild_id
            selector = discord.ui.Select(
                placeholder="🧭 اختر صفحة الخدمات", row=0,
                options=[discord.SelectOption(label=title, value=key, description=description[:100])
                         for key, title, description in _CONTROL_CATEGORIES])

            async def choose_category(interaction):
                if (getattr(interaction.guild, "id", None) != self.guild_id
                        or not await control_authorized(interaction, self.requester_id)):
                    return await deny_control(interaction)
                selected = selector.values[0] if selector.values else None
                if selected not in _CONTROL_CATEGORY_BY_KEY:
                    return await interaction.response.send_message("❌ فئة غير صالحة.", ephemeral=True)
                await _send_control_category(interaction, self.requester_id, self.guild_id, selected)

            selector.callback = choose_category
            self.add_item(selector)

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)


    class ControlServiceCategoryView(_SafeView):
        """Category card list with a service selector and owner rechecks."""
        def __init__(self, requester_id, guild_id, category_key, specs, snapshots):
            super().__init__(timeout=180)
            self.requester_id, self.guild_id, self.category_key = requester_id, guild_id, category_key
            options = [discord.SelectOption(
                label=f"{_control_state_icon(snapshot['state'])} {spec['title']}"[:100],
                value=spec["key"], description=f"{snapshot['state']} — {spec['description']}"[:100])
                for spec, snapshot in zip(specs, snapshots, strict=True)]
            selector = discord.ui.Select(placeholder="اختر خدمة للتفاصيل", row=0,
                                         min_values=1, max_values=1, options=options)

            async def choose_service(interaction):
                if (getattr(interaction.guild, "id", None) != self.guild_id
                        or not await control_authorized(interaction, self.requester_id)):
                    return await deny_control(interaction)
                selected = selector.values[0] if selector.values else None
                if (selected not in _CONTROL_SERVICE_BY_KEY
                        or _CONTROL_SERVICE_BY_KEY[selected]["category"] != self.category_key):
                    return await interaction.response.send_message("❌ خدمة غير صالحة.", ephemeral=True)
                await _send_control_detail(interaction, self.requester_id, self.guild_id, selected)

            selector.callback = choose_service
            self.add_item(selector)

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="⬅️ جميع الفئات", style=discord.ButtonStyle.secondary, row=1)
        async def categories(self, interaction, button):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                return await deny_control(interaction)
            await interaction.response.send_message(
                "🧭 اختر صفحة الخدمات.",
                view=ControlServiceCategoriesView(self.requester_id, self.guild_id), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())


    class ControlServiceActionConfirm(_SafeView):
        """Single-use, request-bound confirmation for service side effects."""
        def __init__(self, requester_id, guild_id, service_key, enabled, expected):
            super().__init__(timeout=90)
            self.requester_id, self.guild_id = requester_id, guild_id
            self.service_key, self.enabled, self.expected = service_key, enabled, expected
            self.used = False
            self._confirmation_lock = asyncio.Lock()

        async def interaction_check(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="⚠️ تأكيد الإجراء", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id)
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message(
                    "⚠️ استُخدم التأكيد بالفعل؛ لم نكرر الإجراء.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await _request_control_action(
                interaction, self.requester_id, self.guild_id, self.service_key, self.enabled,
                expected=self.expected, confirmed=True)

        @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, button):
            claim = await _claim_owner_confirmation(
                self, interaction, self.requester_id, self.guild_id)
            if claim == "unauthorized":
                return await deny_control(interaction)
            if claim == "used":
                return await interaction.response.send_message(
                    "⚠️ انتهى التأكيد.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.stop()
            await interaction.response.send_message("تم الإلغاء؛ لم يتغير شيء.", ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none())


    class ControlServiceDetailView(_SafeView):
        """A specific runtime service and its explicitly bounded actions."""
        def __init__(self, requester_id, guild_id, service_key, snapshot):
            super().__init__(timeout=180)
            self.requester_id, self.guild_id, self.service_key = requester_id, guild_id, service_key
            self.expected = _control_signature(snapshot)
            spec = _CONTROL_SERVICE_BY_KEY[service_key]
            has_action = bool(spec.get("action"))
            unavailable = snapshot["state"] in ("BLOCKED", "NEEDS MIGRATION", "UNKNOWN")
            self.enable.disabled = (not has_action or snapshot["effective"] or unavailable)
            self.disable.disabled = (not has_action or not snapshot["active"])
            self.open_tools.disabled = not bool(spec.get("route"))

        async def authorized(self, interaction):
            if (getattr(interaction.guild, "id", None) != self.guild_id
                    or not await control_authorized(interaction, self.requester_id)):
                await deny_control(interaction)
                return False
            return True

        async def _act(self, interaction, enabled):
            """إصلاح L23: إعادة قراءة حالة الخدمة الفعلية وقت الضغطة من المخزن،
            بدل الاعتماد على اللقطة وقت بناء الصفحة (قد تكون قديمة)."""
            if not await self.authorized(interaction):
                return
            spec = _CONTROL_SERVICE_BY_KEY[self.service_key]
            try:
                schema = await _read_control_schema()
                fresh = _service_snapshot(spec, interaction.guild, schema)
            except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError):
                log.exception("Service click-time snapshot failed for %s", self.service_key)
                return await interaction.response.send_message(
                    "⚠️ تعذّرت قراءة حالة الخدمة الآن؛ لم نغيّر شيئًا. حدّث الصفحة.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            error = _control_action_error(spec, fresh, enabled)
            if error:
                return await interaction.response.send_message(
                    f"⛔ لم يتغير شيء.\n{error}", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            self.expected = _control_signature(fresh)
            await _request_control_action(
                interaction, self.requester_id, self.guild_id, self.service_key, enabled,
                expected=self.expected)

        @discord.ui.button(label="▶️ تشغيل", style=discord.ButtonStyle.success,
                           custom_id="control_service_enable", row=0)
        async def enable(self, interaction, button):
            await self._act(interaction, True)

        @discord.ui.button(label="⏸️ إيقاف", style=discord.ButtonStyle.danger,
                           custom_id="control_service_disable", row=0)
        async def disable(self, interaction, button):
            await self._act(interaction, False)

        @discord.ui.button(label="🧰 أدوات الخدمة", style=discord.ButtonStyle.primary,
                           custom_id="control_service_tools", row=1)
        async def open_tools(self, interaction, button):
            if not await self.authorized(interaction):
                return
            route = _CONTROL_SERVICE_BY_KEY[self.service_key].get("route")
            if route == "shop":
                return await interaction.response.send_message(
                    "🛒 إدارة السجل فقط؛ كل حفظ يحتاج تأكيدًا ولا ينشر بطاقة.",
                    view=ControlShopView(self.requester_id, self.guild_id), ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            if route == "creator_audit":
                return await interaction.response.send_message(
                    "📺 اختر مراجعة بيانات الصنّاع؛ لا نعرض مفاتيح المنصات.",
                    view=ControlAuditView(self.requester_id, self.guild_id), ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            if route == "rooms":
                return await interaction.response.send_message(
                    "🎮 تدقيق الغرف والقنوات؛ المعاينة محدودة ولا تُجري إصلاحًا.",
                    view=ControlStructureView(self.requester_id, self.guild_id), ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            if route == "health":
                return await runtime.health_cmd.callback(interaction)
            if route == "schema":
                return await runtime.update_cmd.callback(interaction, "preview_schema")
            await interaction.response.send_message("⚠️ لا توجد أداة متاحة لهذه الخدمة.", ephemeral=True)

        @discord.ui.button(label="↻ تحديث", style=discord.ButtonStyle.secondary, row=2)
        async def refresh(self, interaction, button):
            if await self.authorized(interaction):
                await _send_control_detail(interaction, self.requester_id, self.guild_id, self.service_key)

        @discord.ui.button(label="⬅️ صفحة الفئة", style=discord.ButtonStyle.secondary, row=2)
        async def back(self, interaction, button):
            if await self.authorized(interaction):
                await _send_control_category(interaction, self.requester_id, self.guild_id,
                                             _CONTROL_SERVICE_BY_KEY[self.service_key]["category"])

        async def interaction_check(self, interaction):
            return await self.authorized(interaction) and await super().interaction_check(interaction)


    class OwnerControlView(_SafeView):
        """Private short-lived control; changes require explicit owner actions."""
        def __init__(self, requester_id):
            super().__init__(timeout=180)
            self.requester_id = requester_id
            games = discord.ui.Select(placeholder="🎮 اختر لعبة لإدارة متابعتها", row=1,
                options=[discord.SelectOption(label=game, value=game)
                         for game in sorted(game_room_identity.known_ids())])

            async def choose_game(interaction):
                if not await control_authorized(interaction, self.requester_id):
                    return await deny_control(interaction)
                game = games.values[0]
                if game not in game_room_identity.known_ids():
                    return await interaction.response.send_message("❌ لعبة غير صالحة.", ephemeral=True)
                await interaction.response.send_message(f"🎮 اختر إجراء للعبة `{game}`.",
                    view=ControlGameActions(self.requester_id, interaction.guild.id, game), ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())

            games.callback = choose_game
            self.add_item(games)
            sources = discord.ui.Select(placeholder="📰 اختر مصدر محتوى مهيأ", row=2,
                options=[discord.SelectOption(label="Epic Free Games", value="epic-free"),
                         discord.SelectOption(label="Steam 100%", value="steam-free"),
                         discord.SelectOption(label="GOG 100%", value="gog-free")] +
                        [discord.SelectOption(label=game, value=f"steamnews-{game}")
                         for game in sorted(safe_source_fetch.supported_news_games())])

            async def choose_source(interaction):
                if not await control_authorized(interaction, self.requester_id):
                    return await deny_control(interaction)
                source = sources.values[0]
                if source not in {"epic-free", "steam-free", "gog-free", *(f"steamnews-{game}" for game in safe_source_fetch.supported_news_games())}:
                    return await interaction.response.send_message("❌ مصدر غير صالح.", ephemeral=True)
                await interaction.response.send_message(f"📰 اختر إجراء للمصدر `{source}`.",
                    view=ControlSourceActions(self.requester_id, interaction.guild.id, source), ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())

            sources.callback = choose_source
            self.add_item(sources)

        async def interaction_check(self, interaction):
            if not await control_authorized(interaction, self.requester_id):
                await deny_control(interaction)
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="🏠 القنوات والغرف", style=discord.ButtonStyle.primary, row=0)
        async def channels_tab(self, interaction, button):
            if not await control_authorized(interaction, self.requester_id):
                return await deny_control(interaction)
            await interaction.response.send_message(
                "🏠 **القنوات والغرف**\nالمعاينات جزئية؛ تغيير الوجهة والإصلاح يتطلبان تأكيدًا.",
                view=ControlStructureView(self.requester_id, interaction.guild.id), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🖼️ الألواح والستريمرز", style=discord.ButtonStyle.primary, row=4)
        async def audits_tab(self, interaction, button):
            if not await control_authorized(interaction, self.requester_id):
                return await deny_control(interaction)
            await interaction.response.send_message("🔎 اختر مراجعة.",
                view=ControlAuditView(self.requester_id, interaction.guild.id), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="💚 الصحة والترحيلات", style=discord.ButtonStyle.primary, row=4)
        async def health_tab(self, interaction, button):
            if not await control_authorized(interaction, self.requester_id):
                return await deny_control(interaction)
            await interaction.response.send_message("💚 **الصحة والترحيلات**",
                view=ControlHealthView(self.requester_id, interaction.guild.id), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🧭 الخدمات", style=discord.ButtonStyle.success)
        async def content_status(self, interaction, button):
            if not await control_authorized(interaction, self.requester_id):
                return await deny_control(interaction)
            await interaction.response.send_message(
                "🧭 **لوحة الخدمات**\nاختر فئة لرؤية الحالة الفعلية والوصف وآخر دورة متاحة. "
                "إجراءات النشر والحذف والتغييرات الحساسة تتطلب تأكيدًا منفصلًا.",
                view=ControlServiceCategoriesView(self.requester_id, interaction.guild.id), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🎮 الألعاب المتابعة", style=discord.ButtonStyle.secondary)
        async def selected_games(self, interaction, button):
            if not await control_authorized(interaction, self.requester_id):
                return await deny_control(interaction)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                games = await asyncio.to_thread(content_game_preferences.list_selected, C.DB_FILE, interaction.guild.id)
                text = ", ".join(games) if games else "لا توجد ألعاب محددة"
            except (sqlite3.Error, OSError, ValueError, TypeError):
                text = "⚠️ تفضيلات الألعاب غير متاحة"
            await interaction.followup.send(
                f"🎮 الألعاب: {text}\nلم نغيّر شيئًا؛ الإدارة من `/content_game`.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🏗️ فحص الهيكل", style=discord.ButtonStyle.secondary)
        async def structure(self, interaction, button):
            if not await control_authorized(interaction, self.requester_id):
                return await deny_control(interaction)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                findings = runtime.preview_server_structure(interaction.guild)
                result = f"🏗️ عناصر للمراجعة من الكاش: {len(findings)}."
            except (AttributeError, TypeError, ValueError):
                result = "⚠️ تعذّر فحص الهيكل."
            await interaction.followup.send(result + " لم نغيّر شيئًا؛ التفاصيل `/update preview_structure`.",
                                           ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🗃️ المخطط والحالات", style=discord.ButtonStyle.secondary)
        async def schema_status(self, interaction, button):
            if not await control_authorized(interaction, self.requester_id):
                return await deny_control(interaction)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                states = await asyncio.to_thread(migration_readiness.inspect, C.DB_FILE)
                missing = sum(state == "missing" for _, state in states)
                review = sum(state == "review" for _, state in states)
                text = f"🗃️ مخطط مقترح: {missing} غير موجود و{review} يحتاج مراجعة."
            except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError):
                text = "⚠️ المخطط غير متاح."
            await interaction.followup.send(
                text + " لم نطبّق ترحيلًا. حالات MVP: `/update preview_mvp`؛ "
                "النتائج لا تؤكد أمان الترحيل أو حالة Discord.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


        @discord.ui.button(label="➕ لعبة أخبار", style=discord.ButtonStyle.success, row=3)
        async def add_dynamic_game(self, interaction, button):
            if not await control_authorized(interaction, self.requester_id):
                return await deny_control(interaction)
            await interaction.response.send_modal(ControlNewsGameModal(self.requester_id, interaction.guild.id))

        @discord.ui.button(label="🎮 إدارة الأخبار", style=discord.ButtonStyle.primary, row=3)
        async def manage_dynamic_games(self, interaction, button):
            if not await control_authorized(interaction, self.requester_id):
                return await deny_control(interaction)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                rows = await asyncio.to_thread(dynamic_news_games.list_games, C.DB_FILE, interaction.guild.id)
            except (sqlite3.Error, OSError, ValueError, TypeError):
                return await interaction.followup.send("⚠️ إعداد الألعاب غير متاح.",
                                                       ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            if not await control_authorized(interaction, self.requester_id):
                return await interaction.followup.send("🔒 انتهت الصلاحية.", ephemeral=True,
                                                       allowed_mentions=discord.AllowedMentions.none())
            if not rows:
                return await interaction.followup.send("لا توجد ألعاب ديناميكية.",
                                                       ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            await interaction.followup.send("اختر لعبة لإدارة أخبارها.",
                                            view=ControlDynamicGamesView(self.requester_id, interaction.guild.id, rows),
                                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="🔧 إصلاح الصلاحيات", style=discord.ButtonStyle.danger, row=3)
        async def fix_permissions(self, interaction, button):
            if not await control_authorized(interaction, self.requester_id):
                return await deny_control(interaction)
            await interaction.response.send_message(
                "⚠️ سيعدّل هذا الصلاحيات وربما أسماء قنوات وأقسام متعددة؛ "
                "قد يتوقف بعد تغييرات جزئية. افحص الهيكل أولاً؛ لا توجد معاينة كاملة أو تراجع تلقائي. "
                "اضغط التأكيد لتنفيذ الإصلاح.",
                view=ControlFixPermissionsConfirm(self.requester_id, interaction.guild.id),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="📋 سجل المحتوى", style=discord.ButtonStyle.secondary, row=3)
        async def outbox_status(self, interaction, button):
            if not await control_authorized(interaction, self.requester_id):
                return await deny_control(interaction)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                counts, truncated = await asyncio.to_thread(content_outbox.audit, C.DB_FILE, interaction.guild.id)
                text = (f"📋 الحجز: {counts['reserved']}، المجهول: {counts['unknown']}، "
                        f"المرسل: {counts['sent']}، غير الصالح: {counts['invalid']}، "
                        f"المراجع المشتركة: {counts['shared_message']}. "
                        f"{'العينة مقطوعة. ' if truncated else ''}")
            except (sqlite3.Error, OSError, ValueError, TypeError):
                text = "⚠️ سجل المحتوى غير متاح. "
            await interaction.followup.send(
                text + "مراجعة فقط؛ لا تثبت حالة Discord ولا تسمح بإعادة إرسال تلقائية.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        @discord.ui.button(label="⭐ مراجعة MVP", style=discord.ButtonStyle.secondary, row=3)
        async def mvp_status(self, interaction, button):
            if not await control_authorized(interaction, self.requester_id):
                return await deny_control(interaction)
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                cases, truncated = await asyncio.to_thread(mvp_audit.pending_cases, C.DB_FILE, interaction.guild.id)
                text = f"⭐ محاولات تحتاج مراجعة: {len(cases)}. {'العينة مقطوعة. ' if truncated else ''}"
            except (sqlite3.Error, OSError, ValueError, TypeError):
                text = "⚠️ مراجعة MVP غير متاحة. "
            await interaction.followup.send(
                text + "قد تكون العمليات جارية أو نتيجتها مجهولة؛ لا يثبت ذلك عدم الإرسال. "
                "للتفاصيل `/update preview_mvp`؛ لا توجد تسوية تلقائية.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="control", description="🔒 معاينة تحكم خاصة للمالك")
    @app_commands.guild_only()
    async def control_cmd(interaction: discord.Interaction):
        if not await control_authorized(interaction):
            return await deny_control(interaction)
        await interaction.response.send_message(
            "🔒 **لوحة المالك**\nلوحة الخدمات مقسّمة إلى Community وGaming & Rooms وCreators و"
            "Support & Shop وModeration وOperations. تغييرات التشغيل مؤقتة للعملية؛ لا تُطبّق migration أو تحديثًا أو حذفًا بلا تأكيد.",
            view=OwnerControlView(interaction.user.id), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())


    def _wipe_preserved_channel(guild, interaction):
        """إصلاح L27: اختيار قناة الإبقاء المستقرة أثناء المسح.
        الأولوية: قناة نظام/سجل مسجّلة في guild_cfg (سجل اللوحات المحفوظة مثل
        trap_warn / admin_rooms) — وإلا روم الأمر الحالي كبديل موثّق في الرد."""
        try:
            panels = runtime.get_cfg(guild.id).get("panels", {})
        except Exception:  # noqa: BLE001 — قراءة الإعداد لا توقف المسح
            log.exception("تعذّرت قراءة guild_cfg لاختيار قناة الإبقاء في السيرفر %s", getattr(guild, "id", "?"))
            panels = {}
        if isinstance(panels, dict):
            for key in ("trap_warn", "admin_rooms"):
                entry = panels.get(key)
                recorded = entry.get("ch") if isinstance(entry, dict) else None
                if type(recorded) is not int or recorded <= 0:
                    continue
                channel = guild.get_channel(recorded)
                if isinstance(channel, discord.TextChannel):
                    return channel, "recorded"
        command_channel = getattr(interaction, "channel", None)
        if isinstance(command_channel, discord.TextChannel):
            return command_channel, "command"
        return None, "unavailable"


    async def _wipe_channel_webhooks(channel):
        """إصلاح L27: حذف ويبهوكس القناة قبل مسحها — يعيد عدد المحذوف.
        يُستدعى داخل try/except عند الاستدعاء؛ الفشل لا يمنع حذف القناة.
        إصلاح إنتاجي: التصنيفات (CategoryChannel) لا تملك webhooks أصلًا —
        كانت تُغرق الكونسول بـ AttributeError لكل قسم أثناء المسح."""
        webhooks_method = getattr(channel, "webhooks", None)
        if not callable(webhooks_method):
            return 0
        try:
            webhooks = await webhooks_method()
        except (discord.HTTPException, OSError):
            log.exception("تعذر جلب ويبهوكس القناة %s أثناء المسح", getattr(channel, "id", "?"))
            return 0
        count = 0
        for webhook in webhooks:
            try:
                await webhook.delete(reason="wipe")
                count += 1
            except (discord.HTTPException, OSError):
                log.exception("تعذر حذف ويبهوك أثناء المسح في القناة %s", getattr(channel, "id", "?"))
        return count


    def _wipe_requester_authorized(interaction, requester_id: int, guild_id: int) -> bool:
        guild = getattr(interaction, "guild", None)
        member = getattr(interaction, "user", None)
        if (getattr(guild, "id", None) != guild_id
                or not isinstance(member, discord.Member)
                or getattr(member, "id", None) != requester_id
                or getattr(member, "bot", True)
                or getattr(getattr(member, "guild", None), "id", None) != guild_id):
            return False
        try:
            return runtime.staff_level(member) >= 5
        except Exception:
            log.warning("Wipe authorization could not be rechecked", exc_info=True)
            return False


    @app_commands.command(name="db_backup",
                          description="📦 نسخة احتياطية مؤقتة من قاعدة البيانات تُرسل لك هنا وتُحذف من القرص فورًا")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @runtime.need_level(5)
    async def db_backup_cmd(interaction: discord.Interaction):
        """نسخة احتياطية ephemeral بلا أي أثر على قرص الاستضافة.

        سياسة المالك: صفر ملفات دائمة داخل ملفات البوت. اللقطة تُبنى في مجلد
        النظام المؤقت (خارج ملفات البوت تمامًا)، تُرفع كمرفق في رد خاص لك وحدك،
        ثم يُحذف المجلد المؤقت فورًا في finally — لا يبقى أي شيء على القرص.
        """
        if interaction.guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        tmp_dir = tempfile.mkdtemp(prefix="cb-backup-")
        try:
            started = datetime.now(timezone.utc)
            snapshot_path, gz_path = await asyncio.to_thread(
                _create_db_snapshot, C.DB_FILE, tmp_dir)
            size = gz_path.stat().st_size
            if size > _BACKUP_MAX_BYTES:
                return await interaction.followup.send(
                    f"⚠️ حجم النسخة المضغوطة ({size / (1024 * 1024):.1f}MB) يتجاوز حد مرفقات "
                    f"ديسكورد (~{_BACKUP_MAX_BYTES / (1024 * 1024):.0f}MB) — لم تُرسل ولا "
                    "حُفظ أي ملف على القرص. راجع سجل التشغيل أو صدّر يدويًا من لوحة الاستضافة.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            duration = (datetime.now(timezone.utc) - started).total_seconds()
            await interaction.followup.send(
                "📦 **نسخة احتياطية مؤقتة**\n"
                f"• الملف: `{gz_path.name}`\n"
                f"• الحجم المضغوط: `{size / 1024:.0f} KB`\n"
                f"• الزمن: `{duration:.1f}s`\n"
                "• الملف المؤقت يُحذف فورًا بعد الإرسال — لا يُخزّن أي شيء في ملفات البوت.",
                file=discord.File(gz_path, filename=gz_path.name),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        except sqlite3.OperationalError as ex:
            log.warning("DB backup failed (sqlite): %s", ex)
            await interaction.followup.send(
                "⚠️ فشل إنشاء النسخة الاحتياطية بسبب قفل أو مشكلة في قاعدة البيانات؛ "
                "لم يتغير شيء ولم يُحفظ أي ملف.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            log.exception("DB backup failed")
            await interaction.followup.send(
                "⚠️ فشل إنشاء النسخة الاحتياطية — التفاصيل في سجل التشغيل؛ "
                "لم يُحفظ أي ملف.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        finally:
            await asyncio.to_thread(shutil.rmtree, tmp_dir, ignore_errors=True)


    @app_commands.command(name="wipe", description="مسح كل شيء مع إبقاء روم واحد لكتابة /setup (خطر شديد)")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @runtime.need_level(5)
    async def wipe_cmd(interaction: discord.Interaction):
        if not _wipe_requester_authorized(interaction, interaction.user.id, interaction.guild.id):
            return await interaction.response.send_message(
                "❌ مش مصرح أو انتهت الصلاحية.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        v = runtime.WipeConfirmView(interaction.user.id, interaction.guild.id)
        v.parent = interaction   # عشان نقدر نعدّل رسالة التأكيد بعدها (صالحة 15 دقيقة)
        await interaction.response.send_message(
            "⚠️ **متأكد؟** ده هيمسح كل حاجة ولا يمكن التراجع.",
            view=v, ephemeral=True)


    class WipeConfirmView(_SafeView):
        def __init__(self, requester_id: int, guild_id: int):
            super().__init__(timeout=120)
            self.requester_id = requester_id
            self.guild_id = guild_id
            self.parent = None       # interaction بتاعة /wipe — بيتيح تعديل الرسالة 15 دقيقة
            self._started = False    # one-shot claim before logging and destructive work
            self._cancelled = False
            self._confirmation_lock = asyncio.Lock()

        async def interaction_check(self, interaction: discord.Interaction) -> bool:
            if not _wipe_requester_authorized(interaction, self.requester_id, self.guild_id):
                await interaction.response.send_message(
                    "❌ التأكيد مرتبط بطالبه وبالسيرفر نفسه؛ انتهت الصلاحية أو سُحبت.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                return False
            return await super().interaction_check(interaction)

        async def on_timeout(self):
            """Expire a pending wipe prompt, but never revoke an already claimed wipe."""
            async with self._confirmation_lock:
                if self._started or self._cancelled:
                    return
                self._cancelled = True
                self.stop()
            # إصلاح L23: نعطّل المكونات وننهي العرض بوضوح — بدون إعادة ربط نفس الـ view
            # المنتهي على الرسالة (كان بيسجّل الـ view المنتهي من جديد).
            for c in self.children:
                c.disabled = True
            try:
                if self.parent is not None:
                    await self.parent.edit_original_response(
                        content="⏳ انتهت صلاحية التأكيد — اكتب `/wipe` تاني لو لسه عايز تمسح.",
                        view=None)
            except Exception:  # noqa: BLE001, S110 — preserved legacy behavior
                pass

        @discord.ui.button(label="✅ أيوه امسح كله", style=discord.ButtonStyle.danger)
        async def yes(self, interaction: discord.Interaction, button):
            if runtime._stale_click(interaction):
                return
            async with self._confirmation_lock:
                if self._cancelled or self._started or self.is_finished():
                    return await interaction.response.send_message(
                        "⏳ انتهى التأكيد أو استُخدم؛ اكتب `/wipe` لطلب جديد.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                if not _wipe_requester_authorized(interaction, self.requester_id, self.guild_id):
                    return await interaction.response.send_message(
                        "❌ مش مصرح.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                await interaction.response.send_modal(
                    runtime.WipeNameModal(self, self.guild_id))

        async def _execute_wipe(self, interaction: discord.Interaction):
            if (self._cancelled or not self._started
                    or not _wipe_requester_authorized(interaction, self.requester_id, self.guild_id)):
                return await interaction.followup.send(
                    "❌ التأكيد غير صالح أو انتهت الصلاحية؛ لم يبدأ المسح.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            guild = interaction.guild
            deleted, skipped = 0, 0
            command_id = getattr(self.parent, "id", None)
            confirmation_id = getattr(interaction, "id", None)
            if (type(command_id) is not int or type(confirmation_id) is not int
                    or not (1 << 22) <= command_id < (1 << 63)
                    or not (1 << 22) <= confirmation_id < (1 << 63)):
                return await interaction.followup.send(
                    "❌ تعذّر التحقق من توقيت المسح؛ لم يبدأ.",
                    ephemeral=True)
            wipe_id = max(command_id, confirmation_id)
            try:
                await asyncio.to_thread(wipe_store.preflight, C.DB_FILE)
            except (sqlite3.Error, OSError, ValueError):
                log.exception("Wipe schema preflight failed")
                return await interaction.followup.send(
                    "❌ قاعدة البيانات غير جاهزة للمسح الآمن؛ لم يبدأ المسح.",
                    ephemeral=True)
            if (self._cancelled
                    or not _wipe_requester_authorized(interaction, self.requester_id, self.guild_id)):
                return await interaction.followup.send(
                    "🔒 انتهت الصلاحية بعد الفحص؛ لم نغيّر موارد Discord.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

            # ── 1) روم الإبقاء اللي هتكتب فيه /setup ──
            # إصلاح L27: قناة الإبقاء المستقرة — نفضّل قناة نظام/سجل مسجّلة في guild_cfg
            # (لوحة trap_warn / لوحة إدارة الرومات المسجّلة)، وإلا روم الأمر نفسها كبديل
            # موثّق في الرد، بدل الاعتماد على روم الأمر فقط.
            kept, preserved_source = _wipe_preserved_channel(guild, interaction)
            if kept is None:
                kept = discord.utils.get(guild.text_channels, name=C.SETUP_CHANNEL)
                if kept is not None:
                    preserved_source = "named"
            if kept is None:
                try:
                    kept = await guild.create_text_channel(C.SETUP_CHANNEL,
                                                           reason="wipe: setup channel")
                    preserved_source = "created"
                except Exception:  # noqa: BLE001 — preserved legacy behavior
                    kept = None
            if kept is None:
                return await interaction.followup.send(
                    "❌ مقدرتش أسيب روم للإبقاء — اتأكد البوت عنده صلاحية إنشاء رومات "
                    "وجرّب تاني. **(ممسحتش حاجة)**", ephemeral=True)
            try:
                await kept.edit(
                    name=C.SETUP_CHANNEL, category=None, slowmode_delay=0,
                    overwrites={guild.default_role: runtime.ov(view_channel=True,
                                                       send_messages=True,
                                                       read_message_history=True)},
                    reason="wipe: keep one channel")
            except Exception:
                log.exception("تعذر تجهيز قناة الإبقاء أثناء wipe في السيرفر %s", guild.id)
                return await interaction.followup.send(
                    "❌ مقدرتش أجهّز روم الإبقاء — اتأكد من صلاحيات البوت وجرّب تاني. "
                    "**(ممسحتش حاجة)**", ephemeral=True)
            kept_id = kept.id
            preserved_note = {
                "recorded": "🛡️ روم الإبقاء: قناة نظام/سجل مسجّلة في إعدادات السيرفر (guild_cfg).",
                "command": "🛡️ روم الإبقاء: روم الأمر نفسها — مفيش قناة نظام مسجّلة في guild_cfg.",
                "named": "🛡️ روم الإبقاء: قناة الإعداد القياسية `" + C.SETUP_CHANNEL + "`.",
                "created": "🛡️ روم الإبقاء: اتنشأت جديدة لأن مفيش قناة متاحة.",
            }.get(preserved_source, "🛡️ روم الإبقاء متاحة للكتابة.")
            try:
                await kept.send(
                    f"🧨 **السيرفر اتمسح بالكامل.**\n"
                    f"{interaction.user.mention} اكتب `/setup` هنا وأنا أبنيه من جديد "
                    f"من الصفر: رتب + رومات + ألواح + حماية.\n"
                    f"{preserved_note}\n"
                    "───────────────\n"
                    "Everything is wiped — type **/setup** here to rebuild from scratch.",
                    delete_after=600)  # [إصلاح F-17] تعليمات ما بعد المسح ذاتية التنظيف بعد 10 دقائق
            except Exception:  # noqa: BLE001, S110 — preserved legacy behavior
                pass

            # ── 2) مسح كل الرومات بكل الأنواع ما عدا روم الإبقاء ──
            # إصلاح جوهري (يصحح إصلاح H28 الخاطئ): ديسكورد لا يحذف أولاد القسم عند حذف القسم.
            # التوثيق الرسمي لـ Discord API: "Deleting a category does not delete its child
            # channels; they will have their parent_id removed" — الاعتماد القديم على الحذف
            # المتتالي كان يترك قنوات يتيمة على السيرفر (سباق مع أحداث CHANNEL_UPDATE).
            # الحذف الآن على مرحلتين: أولاً كل القنوات غير الأقسام حذفًا صريحًا واحدًا واحدًا
            # (مع ويبهوكساتها)، ثم الأقسام نفسها — بلا أي افتراضات ولا تخطٍّ مبني على كاش.
            deleted_channel_ids: set[int] = set()
            webhooks_deleted = 0
            try:
                webhooks_deleted += await _wipe_channel_webhooks(kept)
            except (discord.HTTPException, OSError, AttributeError, TypeError, ValueError):
                log.exception("تعذر حذف ويبهوكس روم الإبقاء %s أثناء المسح", kept_id)
            channels_to_delete = [item for item in list(guild.channels) if item.id != kept_id]
            non_categories = [c for c in channels_to_delete
                              if not isinstance(c, discord.CategoryChannel)]
            categories_to_delete = [c for c in channels_to_delete
                                    if isinstance(c, discord.CategoryChannel)]
            for ch in [*non_categories, *categories_to_delete]:
                # إصلاح L27: ويبهوكس القناة تتشال صراحةً قبل حذف القناة نفسها.
                try:
                    webhooks_deleted += await _wipe_channel_webhooks(ch)
                except (discord.HTTPException, OSError, AttributeError, TypeError, ValueError):
                    log.exception("تعذر حصر/حذف ويبهوكس القناة %s أثناء المسح", getattr(ch, "id", "?"))
                try:
                    await ch.delete(reason="wipe")
                    deleted += 1
                    deleted_channel_ids.add(ch.id)
                except Exception:  # noqa: BLE001 — preserved legacy behavior
                    skipped += 1
            # الثريدز: نجلِب الثريدات النشطة فعليًا من ديسكورد (وليس الكاش فقط —
            # الكاش بعد إعادة تشغيل أو ثريدات خاصة قد يكون ناقصًا).
            # الثريد المؤرشف بيموت مع رومه الأب، والنشط يُحذف صراحةً.
            try:
                threads_result = await guild.fetch_active_threads()
                active_threads = list(getattr(threads_result, "threads", []))
            except Exception:  # noqa: BLE001 — الكاش احتياط لو فشل الجلب
                active_threads = list(getattr(guild, "threads", []))
            for th in active_threads:
                parent_id = getattr(th, "parent_id", None)
                if parent_id == kept_id or parent_id in deleted_channel_ids:
                    continue   # ثريد روم الإبقاء يبقى؛ والثريد بيموت مع رومه المحذوف
                try:
                    await th.delete(reason="wipe")
                    deleted += 1
                except Exception:  # noqa: BLE001, S110 — preserved legacy behavior
                    pass

            # ── 3) الفعاليات وقواعد الفلتر التلقائي القديمة ──
            try:
                for ev in await guild.fetch_scheduled_events():
                    try:
                        await ev.delete(reason="wipe")
                        deleted += 1
                    except Exception:  # noqa: BLE001 — preserved legacy behavior
                        skipped += 1
            except Exception:  # noqa: BLE001, S110 — preserved legacy behavior
                pass
            try:
                for rule in await guild.fetch_automod_rules():
                    try:
                        await rule.delete(reason="wipe")
                        deleted += 1
                    except Exception:  # noqa: BLE001 — preserved legacy behavior
                        skipped += 1
            except Exception:  # noqa: BLE001, S110 — preserved legacy behavior
                pass

            # ── 3.5) مسح شامل على مستوى السيرفر: إيموجي/ستيكرز/ساوندبورد/دعوات + تصفير شاشة الترحيب وOnboarding ──
            # قرار معتمد من المالك: المسح يفرّغ السيرفر فعليًا — لا شيء قديم يبقى ليلمسه /setup
            # بإعادة تسمية أو دمج. أي عنصر يفشل حذفه يُحسب في skipped ويظهر في التقرير النهائي بصدق.
            emojis_deleted = stickers_deleted = sounds_deleted = invites_deleted = 0
            resets_done: list[str] = []
            try:
                for emoji in await guild.fetch_emojis():
                    try:
                        await emoji.delete(reason="wipe")
                        emojis_deleted += 1
                        deleted += 1
                    except Exception:  # noqa: BLE001 — نكمّل الباقي ونحصبه في التقرير
                        skipped += 1
            except Exception:  # noqa: BLE001 — فشل الجلب لا يوقف باقي المسح
                log.exception("تعذر جلب الإيموجي أثناء المسح في السيرفر %s", guild.id)
            try:
                for sticker in list(getattr(guild, "stickers", None) or []):
                    try:
                        await sticker.delete(reason="wipe")
                        stickers_deleted += 1
                        deleted += 1
                    except Exception:  # noqa: BLE001 — نكمّل الباقي
                        skipped += 1
            except Exception:  # noqa: BLE001
                log.exception("تعذر مسح الستيكرز أثناء المسح في السيرفر %s", guild.id)
            try:
                sounds: list = []
                sounds_fetcher = getattr(guild, "fetch_soundboard_sounds", None)
                if callable(sounds_fetcher):
                    sounds = list(await sounds_fetcher())
                else:
                    sounds = list(getattr(guild, "soundboard_sounds", None) or [])
                for sound in sounds:
                    try:
                        await sound.delete(reason="wipe")
                        sounds_deleted += 1
                        deleted += 1
                    except Exception:  # noqa: BLE001 — نكمّل الباقي
                        skipped += 1
            except Exception:  # noqa: BLE001
                log.exception("تعذر مسح الساوندبورد أثناء المسح في السيرفر %s", guild.id)
            try:
                for invite in await guild.invites():
                    try:
                        await invite.delete(reason="wipe")
                        invites_deleted += 1
                        deleted += 1
                    except Exception:  # noqa: BLE001 — نكمّل الباقي
                        skipped += 1
            except Exception:  # noqa: BLE001
                log.exception("تعذر مسح الدعوات أثناء المسح في السيرفر %s", guild.id)
            try:
                await guild.edit_welcome_screen(
                    description="", welcome_channels=[], enabled=False, reason="wipe")
                resets_done.append("شاشة الترحيب")
            except Exception:  # noqa: BLE001 — غير مفعّلة/غير مدعومة = لا شيء يُنظّف
                pass
            try:
                await guild.edit_onboarding(
                    prompts=[], default_channels=[], enabled=False,
                    mode=discord.OnboardingMode.default, reason="wipe")
                resets_done.append("Onboarding")
            except Exception:  # noqa: BLE001 — غير مفعّلة/غير مدعومة = لا شيء يُنظّف
                pass

            # ── 4) الرتب: مسح شامل صارم — كل الرتب تُعاد من /setup بعد المسح ──
            # يُحذف كل ما يمكن حذفه تحت رتبة البوت: @everyone ورتب التكاملات (managed)
            # ثابتة بطبيعتها في ديسكورد، وأي رتبة أعلى من رتبة البوت يرفضها الـ API تقنيًا (403).
            # رتب صاحب الأمر/المالك/OWNER_IDS لم تعد تُحفظ: /setup يعيد بناء الرتب كاملة
            # ويعيّن المؤسس تلقائيًا من OWNER_IDS ورتبة البوت من إعداداته.
            me_top = guild.me.top_role
            for role in list(guild.roles):
                if role.is_default() or role.managed:
                    continue                      # @everyone ورتب البوت/التكامل — ثابتة
                if role >= me_top:
                    skipped += 1                  # فوق البوت — الـ API يرفض حذفها
                    continue
                try:
                    await role.delete(reason="wipe")
                    deleted += 1
                except Exception:  # noqa: BLE001 — preserved legacy behavior
                    skipped += 1

            # ── 4.5) مراجع القنوات القديمة في إعدادات السيرفر نفسه ──
            # أي قناة اتحذفت ممكن تكون لسه مرجعية في إعدادات السيرفر (AFK/النظام/القوانين/...)
            # نصفّرها واحد واحد — فشل حقل واحد ما يعطلش الباقي.
            _refs_reset = False
            for _wipe_label, _wipe_kw in (
                ("AFK", {"afk_channel": None}),
                ("system", {"system_channel": None}),
                ("rules", {"rules_channel": None}),
                ("public updates", {"public_updates_channel": None}),
                ("widget", {"widget_channel": None}),
                ("safety alerts", {"safety_alerts_channel": None}),
            ):
                try:
                    await guild.edit(reason="wipe — مسح المراجع القديمة", **_wipe_kw)
                    _refs_reset = True
                except Exception:  # noqa: BLE001 — الحقل غير مدعوم هنا؛ نكمل
                    pass
            if _refs_reset:
                resets_done.append("مراجع القنوات في إعدادات السيرفر")

            # Database reset and receipt fence commit together, without Discord I/O.
            # إصلاح H28: لو مفيش أي عنصر اتحذف فعلًا من Discord (مثلاً البوت ملوش صلاحيات)
            # ممنوع مسح قاعدة البيانات — عشان البيانات متتضيعش من غير مسح حقيقي.
            if deleted == 0 and skipped > 0:
                return await interaction.followup.send(
                    f"🛑 **ممسحتش حاجة من Discord فعلًا** — كل المحاولات ({skipped}) فشلت "
                    "بدون صلاحيات كافية، وبالتالي **ممسحناش قاعدة البيانات** حماية للبيانات. "
                    "اضبط صلاحيات البوت وجرّب `/wipe` تاني؛ أو اعمل مسح بيانات فقط بتأكيد صريح منفصل.",
                    ephemeral=True)
            try:
                await asyncio.to_thread(wipe_store.clear, C.DB_FILE, guild.id, wipe_id)
            except (sqlite3.Error, OSError, ValueError):
                log.exception("Wipe database transaction failed")
                return await interaction.followup.send(
                    "⚠️ فشل مسح قاعدة البيانات؛ قد تكون بعض عناصر Discord حُذفت. راجع الإدارة.",
                    ephemeral=True)

            # ── 6) الرد ──
            cleaned_note = "، ".join(resets_done)
            try:
                await interaction.followup.send(
                    f"🧨 اتمسح **{deleted}** عنصر — فاضل روم واحد بس: "
                    f"{kept.mention}\n"
                    f"اكتب `/setup` فيه وأنا أبني السيرفر من جديد.\n"
                    f"🧹 تفصيل المسح: قنوات وأقسام وثريدات وفعاليات وفلاتر تلقائية ورتب — "
                    f"إيموجي **{emojis_deleted}** • ستيكرز **{stickers_deleted}** • "
                    f"ساوندبورد **{sounds_deleted}** • دعوات **{invites_deleted}** • "
                    f"ويبهوكس **{webhooks_deleted}**.\n"
                    + (f"🧼 اتظفّت كمان: {cleaned_note}.\n" if cleaned_note else "")
                    + f"🛡️ اتحافظ على **{skipped}** عنصر تقنيًا ماينفعش يتلمس "
                    "(رتب فوق صلاحيات البوت + رتب البوتات/التكاملات المندمجة).",
                    ephemeral=True)
            except Exception:  # noqa: BLE001, S110 — preserved legacy behavior
                pass   # لو روم الأصل اتمسح — الرد الظاهر موجود في روم الإبقاء أصلًا
            try:   # نقفل رسالة التأكيد — الزر مايفضلش شغال بعد ما خلصنا
                if self.parent is not None:
                    await self.parent.edit_original_response(
                        content="🧨 تم المسح — التفاصيل في الرد الظاهر.", view=None)
            except Exception:  # noqa: BLE001, S110 — preserved legacy behavior
                pass

        @discord.ui.button(label="❌ لأ استنى", style=discord.ButtonStyle.secondary)
        async def no(self, interaction: discord.Interaction, button):
            if runtime._stale_click(interaction):
                return
            async with self._confirmation_lock:
                if self._started:
                    return await interaction.response.send_message(
                        "⏳ تأكد المسح بالفعل؛ لا يمكن إلغاؤه بعد بدء التنفيذ.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                if self._cancelled or self.is_finished():
                    return await interaction.response.send_message(
                        "⚠️ انتهى التأكيد.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                if not _wipe_requester_authorized(interaction, self.requester_id, self.guild_id):
                    return await interaction.response.send_message(
                        "❌ مش مصرح.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                self._cancelled = True
                self.stop()
                await interaction.response.edit_message(content="تم الإلغاء.", view=None)


    class WipeNameModal(_SafeModal, title="⚠️ تأكيد المسح"):
        server_name = discord.ui.Label(
            text="اكتب اسم السيرفر بالضبط",
            component=discord.ui.TextInput(max_length=100))

        def __init__(self, view: WipeConfirmView, guild_id: int):
            super().__init__(timeout=120)
            self.wipe_view = view
            self.guild_id = guild_id

        async def on_submit(self, interaction: discord.Interaction):
            guild = interaction.guild
            view = self.wipe_view
            if (self.guild_id != view.guild_id
                    or not _wipe_requester_authorized(interaction, view.requester_id, self.guild_id)):
                return await interaction.response.send_message(
                    "❌ التأكيد غير صالح أو انتهت الصلاحية.", ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            async with view._confirmation_lock:
                if view._cancelled or view._started or view.is_finished():
                    return await interaction.response.send_message(
                        "⚠️ استُخدم التأكيد أو انتهى؛ لم نكرر المسح.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                if not _wipe_requester_authorized(interaction, view.requester_id, self.guild_id):
                    return await interaction.response.send_message(
                        "🔒 انتهت الصلاحية؛ لم يبدأ المسح.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                if self.server_name.component.value != guild.name:
                    view._cancelled = True
                    view.stop()
                    return await interaction.response.send_message(
                        "❌ الاسم غلط؛ اتلغى.", ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none())
                view._started = True
                view.stop()
            try:
                await interaction.response.defer(ephemeral=True, thinking=True)
                channel = await runtime.log_channel(guild, C.CH_SERVER_LOG)
                if channel is None:
                    return await interaction.followup.send(
                        "❌ سجل السيرفر مش متاح؛ استُهلك التأكيد ولم يبدأ المسح. اطلب تأكيدًا جديدًا.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                embed = discord.Embed(
                    title="⚠️ تأكيد مسح السيرفر",
                    description=f"<@{interaction.user.id}>", color=0xE74C3C,
                    timestamp=discord.utils.utcnow())
                await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            except (discord.HTTPException, OSError):
                log.warning("Wipe confirmation log outcome uncertain; destructive action blocked")
                if interaction.response.is_done():
                    return await interaction.followup.send(
                        "❌ تعذّر تأكيد سجل العملية؛ استُهلك التأكيد ولم يبدأ المسح. افحص السجل قبل طلب جديد.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                raise
            if not _wipe_requester_authorized(interaction, view.requester_id, self.guild_id):
                return await interaction.followup.send(
                    "🔒 انتهت الصلاحية بعد التسجيل؛ لم يبدأ المسح.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            await view._execute_wipe(interaction)

    async def _setup_preflight(guild: discord.Guild) -> tuple[str, str]:
        """Collect bounded read-only state for a separate, stale-checked /setup confirmation."""
        me = getattr(guild, "me", None)
        if me is None or not getattr(getattr(me, "guild_permissions", None), "administrator", False):
            raise RuntimeError("Bot administrator permission is unavailable")
        structure = runtime.preview_server_structure(guild)
        gateway = runtime.preview_gateway_permissions(guild)
        panels = await runtime.preview_tracked_panels(guild)
        states = ("different", "unchanged", "untracked", "channel_missing", "different_channel",
                  "message_missing", "not_bot", "unavailable")
        panel_counts = {state: sum(result == state for _key, result in panels) for state in states}
        unresolved_panels = sum(panel_counts[state] for state in states if state not in ("different", "unchanged"))
        preview = (
            "🏗️ **معاينة /setup للقراءة فقط**\n"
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
            return runtime.staff_level(member) >= 5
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
                    "🔒 هذا التأكيد مرتبط بالمؤسس الذي طلبه وفي السيرفر نفسه.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                return False
            return await super().interaction_check(interaction)

        @discord.ui.button(label="⚠️ تأكيد إعداد السيرفر", style=discord.ButtonStyle.danger)
        async def confirm(self, interaction: discord.Interaction, button):
            async with self._confirmation_lock:
                if self.used or self.is_finished():
                    return await interaction.response.send_message(
                        "⚠️ استُخدم التأكيد أو انتهت مهلته؛ لم نكرر الإعداد.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                if not _setup_requester_authorized(interaction, self.requester_id, self.guild_id):
                    return await interaction.response.send_message(
                        "🔒 التأكيد للمالك الأصلي فقط.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                self.used = True
                self.stop()
            await interaction.response.defer(ephemeral=True, thinking=True)
            if not _setup_requester_authorized(interaction, self.requester_id, self.guild_id):
                return await interaction.followup.send(
                    "🔒 انتهت الصلاحية؛ لم يبدأ الإعداد.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            try:
                _preview, current_signature = await runtime._setup_preflight(interaction.guild)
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
                    "🔒 انتهت الصلاحية بعد المعاينة؛ لم يبدأ /setup.",
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            await runtime._execute_confirmed_setup(interaction)

        @discord.ui.button(label="إلغاء", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction: discord.Interaction, button):
            async with self._confirmation_lock:
                if self.used or self.is_finished():
                    return await interaction.response.send_message(
                        "⚠️ انتهى التأكيد أو بدأ الإعداد.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                if not _setup_requester_authorized(interaction, self.requester_id, self.guild_id):
                    return await interaction.response.send_message(
                        "🔒 التأكيد للمالك الأصلي فقط.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                self.used = True
                self.stop()
            await interaction.response.send_message(
                "تم الإلغاء؛ لم ننفذ /setup.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="setup", description="معاينة ترتيب السيرفر ثم تأكيد الإعداد (للمؤسس فقط)")
    @app_commands.default_permissions(administrator=True)
    @runtime.need_level(5)
    async def setup_cmd(interaction: discord.Interaction):
        if interaction.guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            preview, signature = await runtime._setup_preflight(interaction.guild)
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


    @app_commands.command(name="health", description="فحص صحة البوت والاستضافة (الذاكرة / المهام / قاعدة البيانات / التحديث) — للإدارة العليا")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
    async def health_cmd(interaction: discord.Interaction):
        if interaction.guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)

        def _collect_fs_stats():
            rss_mb = runtime._read_rss_mb()
            db_bytes = runtime.os.path.getsize(C.DB_FILE) if runtime.os.path.isfile(C.DB_FILE) else 0
            group_used, group_limit = runtime.runtime_health.cgroup_memory()
            return rss_mb, db_bytes, group_used, group_limit

        rss_mb, db_bytes, group_used, group_limit = await asyncio.to_thread(_collect_fs_stats)
        up_sec = int(max(0, runtime.time.time() - runtime._BOT_STARTED_AT))
        d, rem = divmod(up_sec, 86400)
        h, rem = divmod(rem, 3600)
        m, s = divmod(rem, 60)
        uptime_txt = f"{d}d {h}h {m}m" if d else (f"{h}h {m}m {s}s" if h else f"{m}m {s}s")

        n_tables = runtime.maintenance.table_count(runtime._db)
        ping_ms = round(runtime.bot.latency * 1000)

        all_tasks = [
            ("Lockdown", runtime.lockdown_watchdog),
            ("TempVoice", runtime.temp_voice_cleanup),
            ("SmartRooms", runtime.smart_room_cleanup),
            ("GameRooms", runtime.game_room_cleanup),
            ("GuardedCleanup", runtime._rooms_subsystem.components.guarded_room_cleanup),
            ("VoiceXP", runtime.voice_xp_task),
            ("Streams", runtime.stream_watch_task),
            ("Stats", runtime.stats_task),
            ("AutoSlow", runtime.auto_slow_task),
            ("PurgeExpired", runtime.purge_expired_task),
            ("MVP", runtime.mvp_spotlight_task),
            ("Janitor", runtime.memory_janitor_task),
            ("Presence", runtime.presence_rotator_task),
            ("Sessions", runtime.F.session_scheduler_task),
        ]
        disabled = set()
        if not C.PURGE_EXPIRED_ENABLED:
            disabled.add("PurgeExpired")
        if not runtime._AUTO_ROOM_CLEANUP_ENABLED:
            disabled.update(("TempVoice", "SmartRooms", "GameRooms"))
        if not (C.GAME_ROOM_CLEANUP_ENABLED and runtime._GAME_ROOM_RESERVATIONS_ENABLED):
            disabled.add("GuardedCleanup")
        states = [(name, task.is_running()) for name, task in all_tasks]
        running_cnt = sum(running for _, running in states)
        task_lines = [f"{'🟢' if running else '🟡' if name in disabled else '🔴'} `{name}`"
                      for name, running in states]
        unexpected_stops = any(not running and name not in disabled for name, running in states)
        rss_text = f"{rss_mb:.1f} MiB" if rss_mb > 0 else "غير متاح"
        if group_used is None:
            group_text = "غير متاح"
        elif group_limit is None:
            group_text = f"{group_used / 1048576:.1f} MiB؛ الحد غير معروف"
        else:
            percent = min(999, round(100 * group_used / group_limit))
            group_text = f"{group_used / 1048576:.1f} / {group_limit / 1048576:.1f} MiB ({percent}%)"
        color = 0xF1C40F if (unexpected_stops or group_used is None or group_limit is None
                              or group_used >= group_limit * 0.8) else 0x2ECC71

        e = discord.Embed(
            title="🩺 لوحة صحة البوت والاستضافة",
            color=color, timestamp=discord.utils.utcnow())
        e.add_field(
            name="💾 الذاكرة",
            value=f"ذاكرة عملية البوت: **{rss_text}**\n"
                  f"مجموعة النظام: **{group_text}**\n"
                  f"🖼️ كاش الأصول: `{len(runtime._IMG_ASSET_CACHE)}`\n"
                  "قراءات تقريبية وقد لا تشمل كل الاستضافة.",
            inline=True)
        e.add_field(
            name="⏱️ التشغيل والاستجابة",
            value=f"🕒 **`{uptime_txt}`**\n📡 البينغ: **`{ping_ms} ms`**",
            inline=True)
        e.add_field(
            name="🗄️ قاعدة البيانات",
            value=f"📦 **`{db_bytes / 1024:.1f} KB`**\n📊 الجداول: **`{n_tables}`**",
            inline=True)
        e.add_field(
            name=f"⚙️ المهام المجدولة ({running_cnt}/{len(all_tasks)})",
            value=" • ".join(task_lines),
            inline=False)
        cleanup_status = runtime.room_cleanup_status()
        e.add_field(
            name="🎮 تنظيف غرف الألعاب",
            value=(
                f"`GameRooms`: {'يعمل' if cleanup_status['fast_running'] else 'متوقف'} "
                f"(مُفعّل={'نعم' if cleanup_status['fast_enabled'] else 'لا'})؛ "
                f"فارغة={cleanup_status['empty_grace_seconds']}ث؛ "
                f"لم يُنضم={cleanup_status['never_joined_seconds']}ث.\n"
                f"`GuardedCleanup`: {'يعمل' if cleanup_status['guarded_running'] else 'متوقف'} "
                f"(مُفعّل={'نعم' if cleanup_status['guarded_enabled'] else 'لا'})؛ "
                f"مهلة={cleanup_status['guarded_grace_seconds']}ث. "
                "حالة العملية الحالية فقط؛ الحذف المعلّق يحتفظ بقفل مالكه."
            ),
            inline=False)
        lock_txt = f"🔒 مقفول على سيرفرك فقط (`{len(C.ALLOWED_GUILD_IDS)}`)" if C.STRICT_GUILD_LOCK else "🔓 مفتوح"
        e.add_field(
            name="🔒 الأمان",
            value=f"القفل: {lock_txt}",
            inline=False)
        e.set_footer(text=f"Python {runtime.sys.version.split()[0]} • discord.py {discord.__version__}")
        await interaction.followup.send(embed=e, ephemeral=True)


    @app_commands.command(name="announce", description="إرسال إعلان رسمي + إيفنت ديسكورد اختياري (للإدارة العليا)")
    @app_commands.guild_only()
    @app_commands.describe(
        text="نص الإعلان",
        event_time="وقت الإيفنت بصيغة 2026-12-05 21:00 (بتوقيت مصر — يظهر لكل عضو بتوقيت بلده)")
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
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
            elif vt.timestamp() < runtime.time.time() - 60:
                evt_note = "\n⚠️ الوقت ده فات — الإيفنت متعملش."
                vt = None
        e = discord.Embed(title="📢 إعلان رسمي",
                          description=(f"╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\n{text}"),
                          color=0xF1C40F, timestamp=discord.utils.utcnow())
        if vt is not None:
            e.add_field(name="🕒 الموعد (بتوقيت بلدك)",
                        value=C.discord_ts_full(vt), inline=False)
        e.set_author(name=f"من {interaction.user.display_name}",
                     icon_url=interaction.user.display_avatar.url)
        e.set_footer(text="إعلان رسمي — تابع رتبة @الأخبار عشان ما يفوتكش")
        ping = runtime.get_role(guild, C.NEWS_ROLE)
        await ch.send(
            content=ping.mention if ping else None,
            embed=e,
            delete_after=C.PUBLIC_REPORT_TTL,  # [إصلاح F-18] الإعلان الرسمي مؤقت — التنبيه وصل بالمنشن
            allowed_mentions=discord.AllowedMentions(
                everyone=False, users=False, roles=[ping] if ping else False))
        runtime.push_presence_alert(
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
            except Exception:
                # [إصلاح M-5] نص الاستثناء الخام كان يُرسل للمستخدم — رسالة ثابتة آمنة
                # مع تسجيل التفاصيل داخليًا في السجلات.
                log.exception("Scheduled event creation failed for announce")
                evt_note = ("\n⚠️ الإعلان اتمنشر عادي، لكن إنشاء الإيفنت فشل — "
                            "التفاصيل في سجلات البوت؛ جرّب تاني أو اعمل الإيفنت يدويًا.")
        await interaction.followup.send(
            f"✅ اتنشر في {ch.mention}{evt_note}", ephemeral=True)


    # ── الرتب (الرتب الموجودة والمدعومة فقط — بدون ENGLISH_ROLE الملغاة) ──
    GRANTABLE = [C.CLAN_ROLE, C.VIP_ROLE, C.STREAMER_ROLE, C.PRINCESS_ROLE,
                 C.INTERNATIONAL_ROLE]


    @app_commands.command(name="giverank", description="منح رتبة مميزة")
    @app_commands.describe(member="العضو", rank="الرتبة")
    @app_commands.choices(rank=[app_commands.Choice(name=x, value=x) for x in GRANTABLE])
    @app_commands.default_permissions(kick_members=True)
    @runtime.need_level(3)
    async def giverank_cmd(interaction: discord.Interaction, member: discord.Member,
                           rank: app_commands.Choice[str]):
        r = runtime.get_role(interaction.guild, rank.value)
        if r is None:
            return await interaction.response.send_message("⚠️ الرتبة مش موجودة — `/setup`.",
                                                           ephemeral=True)
        actor = interaction.user
        top = actor.top_role if isinstance(actor, discord.Member) else None
        if top is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        is_real_owner = (actor.id in C.OWNER_IDS or (interaction.guild and actor.id == interaction.guild.owner_id))
        if (runtime._is_trusted_staff_role(interaction.guild, r) or r.permissions.administrator) and not is_real_owner:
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
            # [إصلاح M26] فحوصات الرتب الحقيقية تستغرق وقتًا وقد يضيع توكن التفاعل في 3 ثوانٍ
            # قبل وصول رد المكافأة — defer قبل أي استدعاء Discord API يمنع Unknown interaction.
            await interaction.response.defer(ephemeral=True, thinking=True)
            await member.add_roles(r, reason=f"منح من {interaction.user}")
        except discord.Forbidden:
            return await interaction.followup.send(
                "❌ البوت مش قادر يضيف الرتبة دي (تأكد إن رتبة البوت أعلى منها).", ephemeral=True)
        await interaction.followup.send(
            "✅ تم منح الرتبة المحددة للعضو.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await runtime.log_action(interaction.guild, "🎖️ منح رتبة",
                         f"الرتبة: {rank.value}\nالعضو: {member.mention}\nبواسطة: {interaction.user.mention}",
                         0x2ECC71)


    @app_commands.command(name="takerank", description="سحب رتبة مميزة")
    @app_commands.describe(member="العضو", rank="الرتبة")
    @app_commands.choices(rank=[app_commands.Choice(name=x, value=x) for x in GRANTABLE])
    @app_commands.default_permissions(kick_members=True)
    @runtime.need_level(3)
    async def takerank_cmd(interaction: discord.Interaction, member: discord.Member,
                           rank: app_commands.Choice[str]):
        r = runtime.get_role(interaction.guild, rank.value)
        if r is None or r not in member.roles:
            return await interaction.response.send_message("❌ مش معاه الرتبة دي.",
                                                           ephemeral=True)
        actor = interaction.user
        top = actor.top_role if isinstance(actor, discord.Member) else None
        if top is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        is_real_owner = (actor.id in C.OWNER_IDS or (interaction.guild and actor.id == interaction.guild.owner_id))
        if (runtime._is_trusted_staff_role(interaction.guild, r) or r.permissions.administrator) and not is_real_owner:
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
            # [إصلاح M26] نفس تأمين /giverank: defer قبل API كي لا يجهض التفاعل بانهيار المهلة.
            await interaction.response.defer(ephemeral=True, thinking=True)
            await member.remove_roles(r, reason=f"سحب من {interaction.user}")
        except discord.Forbidden:
            return await interaction.followup.send(
                "❌ البوت مش قادر يسحب الرتبة دي (تأكد إن رتبة البوت أعلى منها).", ephemeral=True)
        await interaction.followup.send(
            "✅ تم سحب الرتبة المحددة من العضو.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await runtime.log_action(interaction.guild, "🎖️ سحب رتبة",
                         f"الرتبة: {rank.value}\nالعضو: {member.mention}\nبواسطة: {interaction.user.mention}",
                         0xE67E22)




    @app_commands.command(name="mvp",
                      description="معاينة أو نشر بطاقة نجم الأسبوع/الشهر بهدوء بدون منشن جماعي (للإدارة)")
    @app_commands.describe(
        period="اختار الفترة (أسبوعي / شهري)",
        publish="نشر فوري في روم الإعلانات بدون منشن؟ (الافتراضي: معاينة لك فقط)",
    )
    @app_commands.choices(period=[
        app_commands.Choice(name="⭐ نجم الأسبوع", value="weekly"),
        app_commands.Choice(name="♛ نجم الشهر", value="monthly"),
    ])
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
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
        res = await runtime._build_mvp_payload(interaction.guild, pkind, pkey, plabel)
        if res is None:
            return await interaction.followup.send("ℹ️ لا توجد نقاط XP مسجلة لهذه الفترة بعد.", ephemeral=True)
        emb, card, winner = res
        try:
            if publish:
                target_ch = runtime.find_text_channel(interaction.guild, C.CH_ANNOUNCE) or runtime.find_text_channel(interaction.guild, C.CH_LEVELUP)
                if target_ch is None:
                    return await interaction.followup.send("❌ روم الإعلانات غير موجود.", ephemeral=True)
                file = discord.File(card, "mvp_card.png")
                try:
                    await target_ch.send(
                        embed=emb, file=file,
                        allowed_mentions=discord.AllowedMentions.none())
                finally:
                    file.close()
                runtime.push_presence_alert(
                    "mvp",
                    f"🏆 {'نجم الشهر' if pkind == 'monthly' else 'نجم الأسبوع'}: {winner.display_name[:24]}",
                    ttl_seconds=3 * 3600,
                )
                # I3: منح مكافأة MVP التلقائية عند النشر الحقيقي (لا عند المعاينة)
                reward_note = ""
                try:
                    rtxt = runtime.F.grant_mvp_reward(interaction.guild.id, winner.id, pkind)
                    reward_note = f"\n🎁 تم منح **{winner.display_name}** مكافأة: {rtxt}"
                except Exception:
                    log.exception("MVP reward failed after card publication")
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

    return SimpleNamespace(
        preview_server_structure=preview_server_structure,
        _setup_preflight=_setup_preflight,
        _setup_requester_authorized=_setup_requester_authorized,
        SetupConfirmView=SetupConfirmView,
        setup_cmd=setup_cmd,
        _read_rss_mb=_read_rss_mb,
        health_cmd=health_cmd,
        announce_cmd=announce_cmd,
        GRANTABLE=GRANTABLE,
        giverank_cmd=giverank_cmd,
        takerank_cmd=takerank_cmd,
        mvp_cmd=mvp_cmd,
        preview_gateway_permissions=preview_gateway_permissions,
        preview_upgrade_overview=preview_upgrade_overview,
        update_cmd=update_cmd,
        operations_summary_cmd=operations_summary_cmd,
        post_daily_operations_summary=post_daily_operations_summary,
        daily_operations_task=daily_operations_task,
        control_cmd=control_cmd,
        OwnerControlView=OwnerControlView,
        ControlServiceCategoriesView=ControlServiceCategoriesView,
        ControlServiceCategoryView=ControlServiceCategoryView,
        ControlServiceDetailView=ControlServiceDetailView,
        ControlServiceActionConfirm=ControlServiceActionConfirm,
        UpdateExecutionConfirm=UpdateExecutionConfirm,
        service_snapshot=_service_snapshot,
        # إصلاح L3: إزالة تصدير service_schema_state — الدالة الداخلية _control_schema_state
        # تُستهلك داخل _service_snapshot فقط، وكان التصدير بلا أي مستهلك حقيقي في الكود.
        ControlGameActions=ControlGameActions,
        ControlSourceActions=ControlSourceActions,
        ControlSourceConfirm=ControlSourceConfirm,
        ControlFixPermissionsConfirm=ControlFixPermissionsConfirm,
        ControlStructureView=ControlStructureView,
        ControlAuditConfirm=ControlAuditConfirm,
        ControlAuditView=ControlAuditView,
        ControlShopView=ControlShopView,
        ControlShopConfirm=ControlShopConfirm,
        ControlShopCreateModal=ControlShopCreateModal,
        ControlShopEditModal=ControlShopEditModal,
        ControlShopStatusModal=ControlShopStatusModal,
        ControlHealthView=ControlHealthView,
        ControlRoomCleanupStopView=ControlRoomCleanupStopView,
        ControlReconcileView=ControlReconcileView,
        ControlReconcileModal=ControlReconcileModal,
        ControlReconcileConfirm=ControlReconcileConfirm,
        ControlRoomPinConfirm=ControlRoomPinConfirm,
        ControlRoomSettingsModal=ControlRoomSettingsModal,
        ControlRoomSettingsConfirm=ControlRoomSettingsConfirm,
        ControlDestinationConfirm=ControlDestinationConfirm,
        ControlNewsGameModal=ControlNewsGameModal,
        ControlDynamicGameActions=ControlDynamicGameActions,
        ControlDynamicGameConfirm=ControlDynamicGameConfirm,
        ControlDynamicGamesView=ControlDynamicGamesView,
        control_authorized=control_authorized,
        wipe_cmd=wipe_cmd,
        db_backup_cmd=db_backup_cmd,
        WipeConfirmView=WipeConfirmView,
        WipeNameModal=WipeNameModal,
        _wipe_channel_webhooks=_wipe_channel_webhooks,
    )


class Admin(commands.Cog):
    """Administrator workflows and read-only upgrade previews."""

    def __init__(self, bindings, safe_view, safe_modal):
        self.components = _make_components(_Runtime(bindings), safe_view, safe_modal)

    async def cog_load(self):
        if C.OPERATIONS_DAILY_SUMMARY_ENABLED and not self.components.daily_operations_task.is_running():
            self.components.daily_operations_task.start()

    async def cog_unload(self):
        if self.components.daily_operations_task.is_running():
            self.components.daily_operations_task.cancel()
