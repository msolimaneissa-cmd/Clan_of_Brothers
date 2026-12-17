# ════════════════════════════════════════════════════════════════
#   config.py — كل الإعدادات والنصوص (عدّل أي نص من هنا من غير
#   ما تلمس منطق البوت في bot.py إطلاقًا)
#   السياسة: العربي والإنجليزي في أسطر/أقسام منفصلة قدر الإمكان
#   وكل الرسائل الصادرة تمر عبر محرك RTL/LTR لتجنّب خلط الاتجاهات
# ════════════════════════════════════════════════════════════════

import os
import re
from datetime import datetime, timedelta, timezone

import bidi_utils as _bidi
import panel_style as _panel_style
import settings

try:
    from zoneinfo import ZoneInfo
except Exception:  # noqa: BLE001 — preserve timezone fallback
    ZoneInfo = None

# ── اسم السيرفر الرسمي ──
# النسخة المزخرفة للرسايل والإيمبدات + نسخة عادية للكارت المصوّر والكونسول
SERVER_NAME = "𝐂𝐥𝐚𝐧 𝐨𝐟 𝐁𝐫𝐨𝐭𝐡𝐞𝐫𝐬"
SERVER_NAME_PLAIN = "Clan of Brothers"
# Runtime identities are configured outside the source tree.
_load_dotenv = settings.load_environment
_load_dotenv()
TOKEN = os.environ.get("DISCORD_TOKEN") or os.environ.get("BOT_TOKEN", "")
OWNER_IDS = settings.env_ids("OWNER_IDS")
GUILD_ID = settings.env_int("GUILD_ID")
PRIMARY_GUILD_ID = settings.env_int("PRIMARY_GUILD_ID")
# [إصلاح H10] توحيد هوية السيرفر الأساسية: أيّ من المعرّفين يصلح fallback للآخر
# كي لا يتعارض الإقلاع (validate_startup يطلب PRIMARY_GUILD_ID) مع مزامنة الأوامر
# (تستخدم GUILD_ID) عند ضبط واحد منهما فقط في بيئة الاستضافة.
# إن جاء الاثنان بقيمتين مختلفتين فعليتين تُرفض البيئة بدل التخمين الصامت.
if GUILD_ID and PRIMARY_GUILD_ID and GUILD_ID != PRIMARY_GUILD_ID:
    raise settings.ConfigurationError(
        'GUILD_ID and PRIMARY_GUILD_ID conflict — set one identity only')
GUILD_ID = GUILD_ID or PRIMARY_GUILD_ID
PRIMARY_GUILD_ID = PRIMARY_GUILD_ID or GUILD_ID
# Explicit opt-in; changing this does not configure a guild destination.
CONTENT_AUTOPUBLISH_ENABLED = os.environ.get("CONTENT_AUTOPUBLISH_ENABLED", "").strip() == "1"
MEMBER_CONTENT_NOTIFICATIONS_ENABLED = os.environ.get("MEMBER_CONTENT_NOTIFICATIONS_ENABLED", "").strip() == "1"
TICKET_FEEDBACK_ENABLED = os.environ.get("TICKET_FEEDBACK_ENABLED", "").strip() == "1"
OPERATIONS_DAILY_SUMMARY_ENABLED = os.environ.get("OPERATIONS_DAILY_SUMMARY_ENABLED", "").strip() == "1"
OPERATIONS_DAILY_SUMMARY_HOUR = settings.env_int("OPERATIONS_DAILY_SUMMARY_HOUR", 9, minimum=0, maximum=23)
GAME_ROOM_RESERVATIONS_ENABLED = os.environ.get("GAME_ROOM_RESERVATIONS_ENABLED", "").strip() == "1"
LFG_NOTIFICATIONS_ENABLED = os.environ.get("LFG_NOTIFICATIONS_ENABLED", "").strip() == "1"
GAME_ROOM_CLEANUP_ENABLED = os.environ.get("GAME_ROOM_CLEANUP_ENABLED", "").strip() == "1"
GAME_ROOM_CLEANUP_GRACE_SECONDS = settings.env_int("GAME_ROOM_CLEANUP_GRACE_SECONDS", 300, minimum=60, maximum=86400)
STREAMER_AUTO_ARCHIVE_ENABLED = os.environ.get("STREAMER_AUTO_ARCHIVE_ENABLED", "").strip() == "1"
LEGACY_CHANNEL_CLEANUP_ENABLED = os.environ.get("LEGACY_CHANNEL_CLEANUP_ENABLED", "").strip() == "1"
AUTO_MIGRATIONS_ENABLED = os.environ.get("AUTO_MIGRATIONS_ENABLED", "").strip() == "1"
# إصلاح C3/C4: التثبيت الجديد يحصل على المخطط الكامل (جداول الاقتصاد والمحتوى و phase*) تلقائيًا،
# عشان /daily و/gift والأوامر المعلنة كلها تشتغل من أول تشغيل. القيمة 0 تعيد السلوك القديم.
PHASE_SCHEMA_BOOTSTRAP = os.environ.get("PHASE_SCHEMA_BOOTSTRAP", "1").strip().lower() not in ("0", "false", "no")
PURGE_EXPIRED_ENABLED = os.environ.get("PURGE_EXPIRED_ENABLED", "").strip() == "1"
STRICT_GUILD_LOCK = os.environ.get("STRICT_GUILD_LOCK", "1").strip().lower() not in ("0", "false", "no")
ALLOWED_GUILD_IDS = ({PRIMARY_GUILD_ID} if PRIMARY_GUILD_ID else set()) | settings.env_ids("ALLOWED_GUILD_IDS")
if GUILD_ID:
    ALLOWED_GUILD_IDS.add(GUILD_ID)


def validate_startup():
    """Reject missing owner/guild identities before connecting to Discord."""
    settings.validate_startup(OWNER_IDS, PRIMARY_GUILD_ID, STRICT_GUILD_LOCK)


_PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))


def _project_path(path: str) -> str:
    if path == ":memory:":
        return path
    return os.path.abspath(path if os.path.isabs(path) else os.path.join(_PROJECT_DIR, path))


DB_FILE = _project_path(os.environ.get("DB_FILE") or "clan_brothers.db")
ASSETS_DIR = _project_path("assets")                  # ملفات GIF المحلية: warning/verify/rules/welcome/roles/shop/tickets
LOG_FILE = _project_path(os.environ.get("LOG_FILE") or os.path.join(".runtime", "bot.log"))
LOG_MAX_BYTES = settings.env_int(
    "LOG_MAX_BYTES", 2 * 1024 * 1024, minimum=2 * 1024 * 1024, maximum=5 * 1024 * 1024)

# Re-export the existing BiDi helpers for compatibility.
_BIDI_AR = _bidi._BIDI_AR
_BIDI_AR_RX = _bidi._BIDI_AR_RX
_BIDI_LATIN_RX = _bidi._BIDI_LATIN_RX
_BIDI_LATIN_EXT_RX = _bidi._BIDI_LATIN_EXT_RX
_BIDI_AR_RUN_RX = _bidi._BIDI_AR_RUN_RX
_BIDI_MD_PREFIX_RX = _bidi._BIDI_MD_PREFIX_RX
_BIDI_LATIN = _bidi._BIDI_LATIN
_BIDI_TOKEN_RX = _bidi._BIDI_TOKEN_RX
_RLM = _bidi._RLM
_LRM = _bidi._LRM
_LRI = _bidi._LRI
_RLI = _bidi._RLI
_PDI = _bidi._PDI
_BIDI_CLEAN_RX = _bidi._BIDI_CLEAN_RX
_english_first_if_bilingual = _bidi._english_first_if_bilingual
CREATOR_SIGNATURE = _bidi.CREATOR_SIGNATURE
append_creator_signature = _bidi.append_creator_signature
bidi_fix = _bidi.bidi_fix
bidi_fit = _bidi.bidi_fit
bidi_name = _bidi.bidi_name
_bidi_fit = _bidi._bidi_fit
bidi_fix_embed = _bidi.bidi_fix_embed
bilingual_text = _bidi.bilingual_text

# ── هوية الألواح الموحّدة (Unified Panel Identity) ──
# نظام التصميم الواحد لكل ما يخرج من البوت: ألوان دلالية ثابتة + زخرفة
# متسقة (فواصل/أقسام/نقاط/شارات/دعوة للتفاعل) + تلميع تلقائي عند النشر.
PANEL_COLORS = _panel_style.PANEL_COLORS
panel_rule = _panel_style.panel_rule
panel_thin_rule = _panel_style.panel_thin_rule
panel_section = _panel_style.panel_section
panel_bullets = _panel_style.panel_bullets
panel_sub_bullets = _panel_style.panel_sub_bullets
panel_steps = _panel_style.panel_steps
panel_badge = _panel_style.panel_badge
panel_cta = _panel_style.panel_cta
panel_kv = _panel_style.panel_kv
panel_footer = _panel_style.panel_footer


def style_panel_embed(embed, *, guild=None):
    """التلميع الموحّد قبل النشر — يبني هوية السيرفر فوق اللوحة الجاهزة."""
    return _panel_style.style_panel_embed(embed, server_name=SERVER_NAME_PLAIN, guild=guild)


# ── [إصلاح H-1/M-1] تنقية نصوص المستخدمين القادمة من مودالات أو مصادر خارجية ──
# (المتجر، بطاقة التعريف، التزكية، مقدمة التذكرة…) قبل نشرها في إيمبدات أو رسائل:
# تهريب ماركداون ومنشنات كي لا يكسر المستخدم بنية الرسالة أو ينتحل تنسيق النظام.
_MD_ESCAPE_RX = re.compile(r"([\\`*_~<>|\[\]])")


def safe_external_text(value, *, limit: int = 0, collapse: bool = False) -> str:
    """تنظيف أي نص من مصدر خارجي قبل وضعه في إيمبد/رسالة/اسم ثريد:
    تهريب ماركداون (بما فيها علامات الإيمبد والأقسام) وتعطيل منشنات الجميع،
    وطي الأسطر الجديدة اختياريًا، ثم قص الطول على الحد المطلوب."""
    text = str(value or "").strip()
    if collapse:
        text = " ".join(text.splitlines()).strip()
    text = text.replace("@everyone", "@\u200beveryone").replace("@here", "@\u200bhere")
    text = _MD_ESCAPE_RX.sub(r"\\\1", text)
    if limit and limit > 0:
        text = text[:limit]
    return text.strip()


def ansi_box(title: str, lines: list[str], color: str = "cyan") -> str:
    """بطاقة Markdown خفيفة ذات عنوان وفاصل ونقاط متسقة على الهاتف."""
    del color  # لون البطاقة يضبطه لون الإيمبد؛ نحافظ على تباين النص وقابليته للنسخ.
    out = [f"> **✦ {bidi_fix(title)}**", "> ───────────────────────"]
    out.extend(f"> ◈ {bidi_fix(line)}" for line in lines if line and line.strip())
    return "\n".join(out)


# ── ألقاب الشرف (التزكية الموثّقة /salute) وإطارات البروفايل (/cosmetics) ──
HONOR_TITLES = [
    (25, "👑 الضهر"),
    (10, "🦅 الصقر"),
    (3,  "🛡️ السند"),
]

PROFILE_FRAMES = {
    "gold":   ("👑 ذهبي ملكي",   0,   (241, 196, 15)),
    "rgb":    ("🌈 نيون RGB",     500, (0, 245, 212)),
    "fire":   ("🔥 ناري متوهّج",    450, (255, 85, 45)),
    "cyan":   ("💎 سماوي نيون",   400, (0, 212, 255)),
    "purple": ("🌌 بنفسجي ملكي",     450, (175, 95, 255)),
}

STREAK_SHIELD_PRICE = 300
CUSTOM_TITLE_PRICE = 400
GIFT_TAX_RATE = 0.05
GIFT_DAILY_LIMIT = 2000

# ── تحدّيات السكواد (Wildcard داخل لوحة روم الألعاب) ──
SQUAD_WILDCARDS = [
    ("🔫 أضعف سلاح فقط!", "كل الفريق يلعب بأضعف سلاح أو مسدس فقط لجولة كاملة!"),
    ("🤫 راوند الصمت الكامل", "ممنوع الكلام في المايك لمدة جولة كاملة — التواصل بالإشارات فقط!"),
    ("🏃 هجوم بدون توقف (Rush B)", "لا تراجع! الفريق كله يهجم مع بعض من أول ثانية في الجولة!"),
    ("🔄 تبديل الأدوار", "كل لاعب يختار شخصية/دور عمره ما بيلعب بيه الجيم ده!"),
    ("🛡️ حماية القائد", "الفريق كله يحمي صاحب الروم كأنه VIP — لو وقع الجيم يخسر التحدي!"),
    ("🎯 بدون سكوب / قريب فقط", "مواجهات قريبة فقط — ممنوع السنايبر أو الضرب من بعيد الجيم ده!"),
    ("⚡ قرار القائد خلال 3 ثواني", "أي أمر يقوله قائد الروم يتنفّذ فورًا خلال 3 ثواني بلا نقاش!"),
    ("🏆 الفوز بدون موت صفر وفيات", "تحدي الشرف: حاولوا تطلعوا بأقل عدد وفيات ممكن في الجيم!"),
]

# ── كلمات لعبة «مين الجاسوس 🕵️» (في الفويس) ──
SPY_WORDS = [
    ("مصر", "دول"), ("السعودية", "دول"), ("اليابان", "دول"),
    ("القهوة", "مشروبات"), ("الشاي", "مشروبات"), ("البيتزا", "أكل"),
    ("الكشري", "أكل"), ("الشاورما", "أكل"), ("البرجر", "أكل"),
    ("كرة القدم", "رياضة"), ("السباحة", "رياضة"), ("الملاكمة", "رياضة"),
    ("Valorant", "ألعاب"), ("Minecraft", "ألعاب"), ("PUBG", "ألعاب"),
    ("GTA V", "ألعاب"), ("FIFA / FC", "ألعاب"), ("Fortnite", "ألعاب"),
    ("المدرسة", "أماكن"), ("المستشفى", "أماكن"), ("المطار", "أماكن"),
    ("السينما", "أماكن"), ("الملاهي", "أماكن"), ("البحر", "أماكن"),
    ("الموبايل", "أشياء"), ("السماعة", "أشياء"), ("الكرسي", "أشياء"),
    ("الطيارة", "مواصلات"), ("القطار", "مواصلات"), ("المترو", "مواصلات"),
]


# ── التوقيت: توقيت مصر (Africa/Cairo) + توقيت ديسكورد الديناميكي لكل عضو ببلده ──
TIMEZONE = os.environ.get("BOT_TIMEZONE", "Africa/Cairo")

# [قرار نهائي] لا تحديث ذاتي ولا نزّل ملفات من GitHub وقت التشغيل — النشر حصريًا عبر
# push على main والاستضافة تعيد البناء تلقائيًا؛ أي نسخة احتياطية دائمة على القرص
# ممنوعة نهائيًا (قرار المالك: مساحة الاستضافة صغيرة ولا تُهدر). الاستثناء الوحيد:
# /db_backup — لقطة مؤقتة في مجلد النظام المؤقت (خارج ملفات البوت) تُرسل مرفقًا
# في رد خاص للمالك ثم تُحذف فورًا؛ لا يبقى أي ملف على قرص الاستضافة.


def _resolve_tz(name: str):
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001, S110 — preserve timezone fallback
            pass
    return timezone(timedelta(hours=2))


BOT_TZ = _resolve_tz(TIMEZONE)


def now_cairo() -> datetime:
    """الوقت الحالي بتوقيت مصر (Africa/Cairo) — timezone-aware."""
    return datetime.now(BOT_TZ)


def discord_ts(dt_or_ts, style: str = "F") -> str:
    """يحوّل أي وقت لوسم ديسكورد ديناميكي <t:UNIX:style> يظهر لكل عضو بتوقيت بلده."""
    if isinstance(dt_or_ts, datetime):
        if dt_or_ts.tzinfo is None:
            dt_or_ts = dt_or_ts.replace(tzinfo=BOT_TZ)
        unix = int(dt_or_ts.timestamp())
    else:
        unix = int(dt_or_ts)
    return f"<t:{unix}:{style}>"


def discord_ts_full(dt_or_ts) -> str:
    """يعرض الوقت الكامل بتوقيت بلد العضو + العدّاد النسبي (<t:UNIX:F> (<t:UNIX:R>))."""
    return f"{discord_ts(dt_or_ts, 'F')} ({discord_ts(dt_or_ts, 'R')})"

# ══════════════════════ الرتب — هوية Clan of Brothers الفخمة ══════════════════════
# ── تصميم أنيق موحّد: إيموجي ┇ عربي · English Bold ──
# كل رتبة بإيموجي مختلف تمامًا — لا تكرار إيموجي بين أي رتبتين في السيرفر
FOUNDER_ROLE = "👑 ┇ المؤسس"
CO_FOUNDER_ROLE = "⚜️ ┇ نائب المؤسس"
HEAD_ADMIN_ROLE = "🛡️ ┇ رئيس الإدارة"
MODERATOR_ROLE = "⚔️ ┇ مشرف"
SUPPORT_ROLE = "🎧 ┇ الدعم الفني"

CLAN_ROLE = "🔥 ┇ أخوة الكلان"
VIP_ROLE = "💎 ┇ نخبة السيرفر"
STREAMER_ROLE = "🎥 ┇ صانع محتوى"
PRINCESS_ROLE = "🌸 ┇ أميرات الكلان"
LEGEND_ROLE = "🌟 ┇ أسطورة الكلان"      # Level 30+ (أو L25 + 60 يوم استمرارية) — القمة
BROTHER_ROLE = "🦁 ┇ من الإخوة"    # Level 18+ (أو L15 + 30 يوم استمرارية) — قلب الكلان
VETERAN_ROLE = "🎯 ┇ محترف"            # Level 10+ (أو L8 + 14 يوم استمرارية) — لاعب متمرّس
ACTIVE_ROLE = "⚡ ┇ متفاعل"              # Level 5+  (أو L3 + 7 أيام استمرارية) — أول ترقية
GAMER_ROLE = "🎮 ┇ لاعب"                  # Level 0+  — رتبة البداية التلقائية فور التفعيل
VERIFIED_ROLE = "✅ ┇ عضو موثّق"
PRO_BOT_ROLE = "⚙️ ┇ نظام الكلان"   # رتبة البوت الرسمي — تحت المؤسس مباشرة ومخفية (hoist=False)
BOTS_ROLE = "🤖 ┇ البوتات"                 # مخفية أيضًا (hoist=False) — البوتات المتصلة تظهر كأعضاء عاديين
INTERNATIONAL_ROLE = "🌍 ┇ عالمي"
# ENGLISH_ROLE (🌐 إنجليزي) أُلغيت نهائيًا — تُحذف تلقائيًا من السيرفرات الحية في /update

NEWS_ROLE = "📢 ┇ إشعارات الأخبار"
PING_ROLE = "🔔 ┇ تنبيهات عامة"
# رتبة النقل الذكية: صلاحياتها صفر على مستوى السيرفر — النقل يتم حصريًا عبر أوامر البوت
# /move و/move_all المُسجّلة والمراقَبة، فتقدر تعمل «ناقل أعضاء» بدون administrator ولا
# أي صلاحية خطيرة (Zero-Betrayal: كل العملية تتسجل في punishment-log باسم المنفّذ).
MOVER_ROLE = "🚚 ┇ ناقل الأعضاء"

# خريطة الترقية التلقائية لأسماء الرتب القديمة عند إعادة تشغيل /setup أو /update (بدون تكرار)
LEGACY_ROLE_RENAMES = {
    # الجيل العربي فقط (بعد عربنة الأسماء) — الجيل الثنائي السابق يُرقّى لنفس الاسم
    "👑 ┇ المؤسس · 𝗙𝗼𝘂𝗻𝗱𝗲𝗿": FOUNDER_ROLE,
    "⚜️ ┇ نائب المؤسس · 𝗖𝗼-𝗙𝗼𝘂𝗻𝗱𝗲𝗿": CO_FOUNDER_ROLE,
    "🛡️ ┇ رئيس الإدارة · 𝗛𝗲𝗮𝗱 𝗔𝗱𝗺𝗶𝗻": HEAD_ADMIN_ROLE,
    "⚔️ ┇ مشرف · 𝗠𝗼𝗱𝗲𝗿𝗮𝘁𝗼𝗿": MODERATOR_ROLE,
    "🎧 ┇ الدعم الفني · 𝗦𝘂𝗽𝗽𝗼𝗿𝘁": SUPPORT_ROLE,
    "🔥 ┇ أخوة الكلان · 𝗖𝗹𝗮𝗻 𝗕𝗿𝗼𝘁𝗵𝗲𝗿": CLAN_ROLE,
    "💎 ┇ نخبة السيرفر · 𝗩𝗜𝗣": VIP_ROLE,
    "🎥 ┇ صانع محتوى · 𝗦𝘁𝗿𝗲𝗮𝗺𝗲𝗿": STREAMER_ROLE,
    "🌸 ┇ أميرات الكلان · 𝗟𝗮𝗱𝗶𝗲𝘀": PRINCESS_ROLE,
    "🌟 ┇ أسطورة الكلان · 𝗟𝗲𝗴𝗲𝗻𝗱": LEGEND_ROLE,
    "🦁 ┇ من الإخوة · 𝗕𝗿𝗼𝘁𝗵𝗲𝗿𝗵𝗼𝗼𝗱": BROTHER_ROLE,
    "🎯 ┇ محترف · 𝗩𝗲𝘁𝗲𝗿𝗮𝗻": VETERAN_ROLE,
    "⚡ ┇ متفاعل · 𝗔𝗰𝘁𝗶𝘃𝗲": ACTIVE_ROLE,
    "🎮 ┇ لاعب · 𝗚𝗮𝗺𝗲𝗿": GAMER_ROLE,
    "✅ ┇ عضو موثّق · 𝗩𝗲𝗿𝗶𝗳𝗶𝗲𝗱": VERIFIED_ROLE,
    "⚙️ ┇ نظام الكلان · 𝗖𝗕 𝗣𝗿𝗼 𝗕𝗼𝘁": PRO_BOT_ROLE,
    "🤖 ┇ البوتات · 𝗕𝗼𝘁𝘀": BOTS_ROLE,
    "🌍 ┇ عالمي · 𝗜𝗻𝘁𝗲𝗿𝗻𝗮𝘁𝗶𝗼𝗻𝗮𝗹": INTERNATIONAL_ROLE,
    "📢 ┇ إشعارات الأخبار · 𝗡𝗲𝘄𝘀": NEWS_ROLE,
    "🔔 ┇ تنبيهات عامة · 𝗔𝗹𝗲𝗿𝘁𝘀": PING_ROLE,
    "🚚 ┇ ناقل الأعضاء · 𝗠𝗼𝘃𝗲𝗿𝘀": MOVER_ROLE,
    # الجيل الثنائي الأقدم (فواصل ·) — بدون تكرار ولا فقدان أعضاء
    "⚜️ ┇ النائب · 𝗖𝗼-𝗙𝗼𝘂𝗻𝗱𝗲𝗿": CO_FOUNDER_ROLE,
    "💎 ┇ النخبة · 𝗩𝗜𝗣": VIP_ROLE,
    "👑 ┇ أسطورة · 𝗟𝗲𝗴𝗲𝗻𝗱": LEGEND_ROLE,
    "🔥 ┇ محترف · 𝗩𝗲𝘁𝗲𝗿𝗮𝗻": VETERAN_ROLE,
    "⚡ ┇ نظام الكلان · 𝗖𝗕 𝗣𝗿𝗼 𝗕𝗼𝘁": PRO_BOT_ROLE,
    # الجيل الأقدم (فواصل ・ و ｜)
    "⚜️・النائب｜𝗖𝗼-𝗙𝗼𝘂𝗻𝗱𝗲𝗿": CO_FOUNDER_ROLE,
    "💎・النخبة｜𝗩𝗜𝗣": VIP_ROLE,
    "👑・أسطورة｜𝗟𝗲𝗴𝗲𝗻𝗱": LEGEND_ROLE,
    "🔥・محترف｜𝗩𝗲𝘁𝗲𝗿𝗮𝗻": VETERAN_ROLE,
    "⚡・نظام الكلان｜𝗖𝗕 𝗣𝗿𝗼 𝗕𝗼𝘁": PRO_BOT_ROLE,
    "👑・المؤسس｜𝗙𝗼𝘂𝗻𝗱𝗲𝗿": FOUNDER_ROLE,
    "⚜️・شريك التأسيس｜𝗖𝗼-𝗙𝗼𝘂𝗻𝗱𝗲𝗿": CO_FOUNDER_ROLE,
    "🛡️・رئيس الإدارة｜𝗛𝗲𝗮𝗱 𝗔𝗱𝗺𝗶𝗻": HEAD_ADMIN_ROLE,
    "⚖️・المشرف｜𝗠𝗼𝗱𝗲𝗿𝗮𝘁𝗼𝗿": MODERATOR_ROLE,
    "🎧・الدعم｜𝗦𝘂𝗽𝗽𝗼𝗿𝘁": SUPPORT_ROLE,
    "⚔️・محارب الكلان｜𝗖𝗹𝗮𝗻 𝗪𝗮𝗿𝗿𝗶𝗼𝗿": CLAN_ROLE,
    "💎・نخبة السيرفر｜𝗘𝗹𝗶𝘁𝗲": VIP_ROLE,
    "📺・ستريمر｜𝗦𝘁𝗿𝗲𝗮𝗺𝗲𝗿": STREAMER_ROLE,
    "🌸・بنات｜𝗚𝗶𝗿𝗹𝘀": PRINCESS_ROLE,
    "🎮・جيمر｜𝗚𝗮𝗺𝗲𝗿": GAMER_ROLE,
    "🌟・الأسطورة｜𝗟𝗲𝗴𝗲𝗻𝗱": LEGEND_ROLE,
    "🧡・الإخوة｜𝗕𝗿𝗼𝘁𝗵𝗲𝗿𝘀": BROTHER_ROLE,
    "⭐・المتميزون｜𝗔𝗰𝘁𝗶𝘃𝗲": ACTIVE_ROLE,
    "✅・موثّق｜𝗩𝗲𝗿𝗶𝗳𝗶𝗲𝗱": VERIFIED_ROLE,
    "🌍・عالمي｜𝗜𝗻𝘁𝗲𝗿𝗻𝗮𝘁𝗶𝗼𝗻𝗮𝗹": INTERNATIONAL_ROLE,
    "📢・الأخبار｜𝗔𝗻𝗻𝗼𝘂𝗻𝗰𝗲𝗺𝗲𝗻𝘁𝘀": NEWS_ROLE,
    "🔔・تنبيهات｜𝗔𝗹𝗲𝗿𝘁𝘀": PING_ROLE,
}

# مستوى الصلاحية: 5 مؤسس/مالك — 4 رئيس أدمن — 3 مشرف — 2 دعم — 1 عضو
STAFF_LEVELS = {
    FOUNDER_ROLE: 5,
    CO_FOUNDER_ROLE: 4,   # بدون /wipe — نزعنا الـ admin وبنزّل مستوى الأوامر كمان
    HEAD_ADMIN_ROLE: 4,
    MODERATOR_ROLE: 3,
    SUPPORT_ROLE: 2,
}

# الهرم كما يُرتَّب تلقائيًا تحت رتبة البوت (من فوق لتحت)
# ⚙️ نظام الكلان (رتبة البوت) تحت المؤسس مباشرة وقبل نائب المؤسس — لكن hoist=False فمخفية من العمود اليمين
ROLE_HIERARCHY = [
    # الإدارة (يدوية فقط من المؤسس/الإدارة)
    FOUNDER_ROLE,
    # بوت الكلان الرسمي: الموضع الهرمي تحت المؤسس مباشرة — ظهور مخفي
    PRO_BOT_ROLE,
    CO_FOUNDER_ROLE, HEAD_ADMIN_ROLE, MODERATOR_ROLE, SUPPORT_ROLE,
    # الكلان والرتب الخاصة (تُمنح يدويًا فقط بعد المراجعة — لا تُختار من لوحة الرتب)
    CLAN_ROLE, VIP_ROLE, STREAMER_ROLE, PRINCESS_ROLE,
    # سلّم الترقي التلقائي بالمستويات والاستمرارية (من القمة للبداية: Legend ← Brotherhood ← Veteran ← Active ← Gamer)
    LEGEND_ROLE, BROTHER_ROLE, VETERAN_ROLE, ACTIVE_ROLE, GAMER_ROLE, VERIFIED_ROLE,
    BOTS_ROLE, INTERNATIONAL_ROLE,
    # التنبيهات
    NEWS_ROLE, PING_ROLE,
    # النقل الذكي عبر أوامر البوت
    MOVER_ROLE,
]

# رتب التنبيهات — mentionable=False لحماية السيرفر من Mass-Ping الأعضاء العاديين؛
# البوت (Administrator) والإدارة العليا (mention_everyone) يعملوا لها منشن حقيقي بأمان
# إصلاح L2: القائمة البيضاء لأسماء الرتب المسموح إبقاؤها mentionable — كانت فارغة ميتة؛
# الآن تُقرأ من البيئة (أسماء مفصولة بفواصل). الافتراضي فارغ = منع المنشن لكل الرتب (السلوك الحالي).
MENTIONABLE_ROLES = tuple(
    name.strip() for name in os.environ.get("MENTIONABLE_ROLES", "").split(",") if name.strip())

# رتب الإدارة: (الاسم، اللون، hoist، صلاحيات مفتاحية)
# 🔒 تحصين كامل ضد الخيانة والغدر (Zero-Betrayal):
# لا أحد تحت المؤسس يملك administrator أو manage_guild أو manage_roles أو manage_channels
# أو manage_webhooks أو mention_everyone — كل العمليات الحساسة تتم عبر أوامر البوت المسجّلة والمراقَبة فقط!
STAFF_ROLE_DEFS = [
    (FOUNDER_ROLE, 0xF1C40F, True, ["administrator"]),
    # النائب: صلاحيات تنفيذية عليا عبر البوت بدون تدمير القنوات/الرتب/إعدادات السيرفر
    (CO_FOUNDER_ROLE, 0xE67E22, True, [
        "manage_messages", "manage_threads", "manage_nicknames",
        "kick_members", "ban_members", "moderate_members",
        "view_audit_log", "move_members", "mute_members",
        "deafen_members", "manage_events"]),
    # رئيس الإدارة: إشراف وتنفيذ كامل بدون manage_roles/manage_channels/manage_guild/mention_everyone
    (HEAD_ADMIN_ROLE, 0xE74C3C, True, [
        "manage_messages", "manage_threads", "manage_nicknames",
        "kick_members", "ban_members", "moderate_members",
        "view_audit_log", "move_members", "mute_members",
        "deafen_members", "manage_events"]),
    # المشرف: تنظيم الشات والفويس والطرد فقط (بدون حظر نهائي ولا رتب ولا قنوات)
    (MODERATOR_ROLE, 0x3498DB, True, [
        "manage_messages", "manage_threads", "kick_members", "moderate_members",
        "view_audit_log", "manage_nicknames", "move_members", "mute_members",
        "deafen_members"]),
    # الدعم الفني: مساعدة الأعضاء والتذاكر والنظام بدون مسح جماعي ولا طرد ولا حظر
    (SUPPORT_ROLE, 0x9B59B6, True, [
        "moderate_members", "manage_nicknames", "move_members", "mute_members"]),
]

SPECIAL_ROLE_DEFS = [
    (PRO_BOT_ROLE, 0xFF8C2A, False),   # مخفية (hoist=False) — الموضع الهرمي فقط تحت المؤسس
    (CLAN_ROLE, 0xC0392B, True),
    (VIP_ROLE, 0x00D1FF, True),
    (STREAMER_ROLE, 0x9146FF, True),
    (PRINCESS_ROLE, 0xFF69B4, True),
    (LEGEND_ROLE, 0xFFD700, True),
    (BROTHER_ROLE, 0xE74C3C, True),
    (VETERAN_ROLE, 0xF97316, True),
    (ACTIVE_ROLE, 0x2ECC71, True),
    (GAMER_ROLE, 0x5865F2, True),
    (VERIFIED_ROLE, 0x2ECC71, False),
    (BOTS_ROLE, 0x00D4FF, False),      # مخفية — البوتات تظهر كأعضاء عاديين (حد ديسكورد)
    (INTERNATIONAL_ROLE, None, False),
    (NEWS_ROLE, 0x1ABC9C, False),
    (PING_ROLE, 0xF1C40F, False),
    (MOVER_ROLE, 0x16A085, False),   # صلاحيات صفر — النقل عبر /move و /move_all فقط
]

# رتب المستويات والاستمرارية التلقائية:
# (الحد الأدنى للمستوى العادي، الحد الأدنى للمستوى مع الاستمرارية، أيام التواجد بالسيرفر أو الستريك المكافئ، الرتبة)
# البداية تلقائيًا فور التفعيل: 🎮 Gamer ثم يصعد تلقائيًا مع المستوى والاستمرارية!
LEVEL_PROGRESSION = [
    (0,  0,  0,  0,  GAMER_ROLE),    # البداية فور التفعيل
    (5,  3,  7,  5,  ACTIVE_ROLE),   # L5 أو (L3 + 7 أيام بالسيرفر / ستريك 5)
    (10, 8,  14, 10, VETERAN_ROLE),  # L10 أو (L8 + 14 يوم بالسيرفر / ستريك 10)
    (18, 15, 30, 15, BROTHER_ROLE),  # L18 أو (L15 + 30 يوم بالسيرفر / ستريك 15)
    (30, 25, 60, 25, LEGEND_ROLE),   # L30 أو (L25 + 60 يوم بالسيرفر / ستريك 25)
]
PROGRESSION_ROLE_NAMES = [r for _, _, _, _, r in LEVEL_PROGRESSION]

# رتب المستويات الأساسية للعرض والتوافق: (الحد الأدنى للمستوى، الرتبة)
LEVEL_ROLE_RULES = [(lvl, role) for lvl, _, _, _, role in LEVEL_PROGRESSION]

# ══════════════════════ الأمان 🔒 ══════════════════════
# 🔒 [قرار المالك] إغلاق الشات/الثريدس العام بالكامل — صفر صلاحيات كتابة عامة:
# كل القنوات الثابتة (شات/تعريف/اقتراحات/ميديا/ألعاب) تتحول لوحات عرض فقط للأعضاء،
# والكتابة للأعضاء تحصل حصريًا داخل الغرف المؤقتة (غرف الألعاب/الفويس المؤقت) وإلا
# في المساحات الخاصة المحكومة أصلاً (تذاكر الدعم + شات الكلان).
# الميزات التفاعلية ما تتأثرش: التعريف والاقتراحات يشتغلوا بأزرار ومودالات ينشرهم البوت،
# والبوت والإدارة يكتبون طبيعي في كل مكان. غيّر القيمة لـ False لرجوع الوضع القديم.
PUBLIC_CHAT_LOCKDOWN = True
# ⏳ [قرار المالك] حد عمر ردود البوت المؤقتة (الأوامر ورسايل الأزرار الـ ephemeral):
# أي رد مؤقت للبوت يُحذف تلقائيًا بعد هذا العدد من الثواني عشان ما تفضلش رسايل البوت
# موجودة طول الوقت عند المستخدم. الرسايل التفاعلية (اللي فيها أزرار/قوائم) بتتحذف
# لما تنتهي مهلة الواجهة نفسها، واللوحات الثابتة (القوانين/التفعيل/الروومات/المتجر…)
# مش متأثرة إطلاقًا — دي الرسايل الأساسية وبتفضل موجودة. صفر = تعطيل التنظيف.
EPHEMERAL_MSG_TTL = 120
# ⏳ عمر تقارير الأوامر العامة (تقرير إتمام /setup مثلًا) قبل حذفها تلقائيًا.
PUBLIC_REPORT_TTL = 600
# ⏳ [إصلاح F-17] عمر بطاقة الترحيب قبل حذفها تلقائيًا — لواحدة لكل عضو جديد
# وبتتراكم في روم الترحيب للأبد بدونها. زر الترحيب (+10XP) يظل شغالًا خلال النافذة.
WELCOME_MSG_TTL = 900
# 🔒 صلاحيات @everyone الحد الأدنى المطلق — مفيش أي غريب يشوف أو يكتب أو يدخل فويس قبل التفعيل!
# القناتان الوحيدتان المفتوحتان للزوار قبل التفعيل عبر Channel Overwrites صريحة هما: القوانين + التفعيل فقط!
EVERYONE_SAFE_PERMS = [
    "read_message_history",
    "use_application_commands",
]
# سلّم صلاحيات رتب التوثيق والمستويات — تراكمي كامل داخل كل رتبة حتى تبقى الرتب نظيفة بدون تكرار.
# تحت إغلاق الشات العام: صفر صلاحيات ثريدات عامة لأي رتبة أعضاء — الثريدات داخل الغرف المؤقتة
# تحصل صلاحياتها من Channel Overwrites صريحة لكل مشارك، مش من رتبة عامة.
LEVEL_ROLE_PERMS = {
    VERIFIED_ROLE: [
        "read_message_history", "add_reactions",
        "use_application_commands",
        "connect", "speak", "stream", "use_voice_activation",
    ],
    ACTIVE_ROLE: ["change_nickname"],
    VETERAN_ROLE: ["change_nickname", "use_external_emojis"],
    BROTHER_ROLE: ["change_nickname", "use_external_emojis", "attach_files", "embed_links"],
    LEGEND_ROLE: ["change_nickname", "use_external_emojis", "attach_files", "embed_links"],
}
# إصلاح L1: حُذف REQUIRE_2FA — كان إعدادًا ميتًا؛ Discord API يرفض إلزام 2FA من البوت
# (mfa_level يرفض 403). إلزام 2FA للطاقم يُفعّل يدويًا من إعدادات السيرفر، والفحص الدوري
# للرتب الطاقم بلا 2FA (I12) يجري في الفحص النصي للرتب في harden_guild لا عبر هذا الإعداد.
VERIFY_LEVEL = "medium"   # عضو جديد: إيميل مؤكد + حساب قديم شوية (ضد الحسابات الوهمية)
CONTENT_FILTER = "all_members"  # فحص المحتوى لكل الرسايل

# ══════════════════════ الجنسيات ══════════════════════
ARAB_NATIONS = [
    ("🇪🇬", "مصر"), ("🇸🇦", "السعودية"), ("🇦🇪", "الإمارات"), ("🇰🇼", "الكويت"),
    ("🇶🇦", "قطر"), ("🇧🇭", "البحرين"), ("🇴🇲", "عُمان"), ("🇾🇪", "اليمن"),
    ("🇮🇶", "العراق"), ("🇸🇾", "سوريا"), ("🇱🇧", "لبنان"), ("🇯🇴", "الأردن"),
    ("🇵🇸", "فلسطين"), ("🇱🇾", "ليبيا"), ("🇹🇳", "تونس"), ("🇩🇿", "الجزائر"),
    ("🇲🇦", "المغرب"), ("🇲🇷", "موريتانيا"), ("🇸🇩", "السودان"), ("🇸🇴", "الصومال"),
    ("🇩🇯", "جيبوتي"), ("🇰🇲", "جزر القمر"),
]

FOREIGN_NATIONS = [
    ("🇺🇸", "أمريكا"), ("🇬🇧", "بريطانيا"), ("🇫🇷", "فرنسا"), ("🇩🇪", "ألمانيا"),
    ("🇪🇸", "إسبانيا"), ("🇮🇹", "إيطاليا"), ("🇳🇱", "هولندا"), ("🇸🇪", "السويد"),
    ("🇰🇷", "كوريا الجنوبية"), ("🇨🇳", "الصين"), ("🇹🇷", "تركيا"), ("🇮🇷", "إيران"),
    ("🇵🇰", "باكستان"), ("🇮🇳", "الهند"), ("🇧🇩", "بنغلاديش"), ("🇮🇩", "إندونيسيا"),
    ("🇲🇾", "ماليزيا"), ("🇷🇺", "روسيا"), ("🇺🇦", "أوكرانيا"), ("🇧🇷", "البرازيل"),
    ("🇨🇦", "كندا"), ("🇦🇺", "أستراليا"), ("🇯🇵", "اليابان"), ("🇲🇽", "المكسيك"),
]

# ترقية تلقائية لأسماء رتب الدول الأجنبية القديمة (الثنائية الإنجليزية+العربية) للاسم العربي بدون تكرار
_LEGACY_FOREIGN_OLD = [
    ("🇺🇸", "USA · أمريكا"), ("🇬🇧", "UK · بريطانيا"), ("🇫🇷", "France · فرنسا"),
    ("🇩🇪", "Germany · ألمانيا"), ("🇪🇸", "Spain · إسبانيا"), ("🇮🇹", "Italy · إيطاليا"),
    ("🇳🇱", "Netherlands · هولندا"), ("🇸🇪", "Sweden · السويد"), ("🇰🇷", "South Korea · كوريا"),
    ("🇨🇳", "China · الصين"), ("🇹🇷", "Turkey · تركيا"), ("🇮🇷", "Iran · إيران"),
    ("🇵🇰", "Pakistan · باكستان"), ("🇮🇳", "India · الهند"), ("🇧🇩", "Bangladesh · بنغلاديش"),
    ("🇮🇩", "Indonesia · إندونيسيا"), ("🇲🇾", "Malaysia · ماليزيا"), ("🇷🇺", "Russia · روسيا"),
    ("🇺🇦", "Ukraine · أوكرانيا"), ("🇧🇷", "Brazil · البرازيل"), ("🇨🇦", "Canada · كندا"),
    ("🇦🇺", "Australia · أستراليا"), ("🇯🇵", "Japan · اليابان"), ("🇲🇽", "Mexico · المكسيك"),
]
for (_oe, _obilingual), (_ne, _narabic) in zip(_LEGACY_FOREIGN_OLD, FOREIGN_NATIONS):
    LEGACY_ROLE_RENAMES[f"{_oe} {_obilingual}"] = f"{_ne} {_narabic}"

def nation_role_name(emoji, country):
    return f"{emoji} {country}"

ALL_NATION_NAMES = [nation_role_name(e, c) for e, c in ARAB_NATIONS + FOREIGN_NATIONS]

# ══════════════════════ الألعاب (10) — بأسمائها الواقعية الرسمية ══════════════════════
GAMES = [
    ("🎯", "Valorant"),
    ("🪖", "PUBG Mobile"),
    ("💣", "Call of Duty"),
    ("🚗", "GTA V"),
    ("⚽", "EA Sports FC"),
    ("🛡️", "Fortnite"),
    ("🔥", "Free Fire"),
    ("⛏️", "Minecraft"),
    ("🚀", "Rocket League"),
    ("🐉", "League of Legends"),
]

def game_role_name(emoji, name):
    return f"{emoji} {name}"

GAME_ROLE_NAMES = [game_role_name(e, n) for e, n in GAMES]

# ══════════════════════ الأقسام الرئيسية والقنوات الثابتة — عربي فقط (العلامات اللاتينية فقط تبقى) ══════════════════════
CAT_GATEWAY = "🚪 ┇ البوابة"
CAT_NEWS = "📣 ┇ الأخبار والإنجازات"
CAT_STREAMS = "📺 ┇ صنّاع المحتوى"
CAT_GENERAL = "💬 ┇ العام"
CAT_COMMUNITY = "🌐 ┇ المجتمع"
CAT_GAMING = "🎮 ┇ الألعاب"
CAT_SHOP = "🛒 ┇ السوق والدعم"
CAT_OPS = "🔐 ┇ إدارة الطاقم"
CAT_AFK = "🔇 ┇ الغياب"   # آخر قسم في السيرفر — روم AFK الصوتية وحدها داخله

LEGACY_CATEGORY_RENAMES = {
    "🚪 ┇ Gateway": CAT_GATEWAY,
    "🚪 ┇ البوابة ｜ 𝗚𝗮𝘁𝗲𝘄𝗮𝘆": CAT_GATEWAY,
    "🚪 ┇ 𝗚𝗮𝘁𝗲𝘄𝗮𝘆": CAT_GATEWAY,
    "📣 ┇ News & Achievements": CAT_NEWS,
    "📣 ┇ الأخبار والإنجازات ｜ 𝗡𝗲𝘄𝘀": CAT_NEWS,
    "📣 ┇ 𝗡𝗲𝘄𝘀 & 𝗔𝗰𝗵𝗶𝗲𝘃𝗲𝗺𝗲𝗻𝘁𝘀": CAT_NEWS,
    "📺 ┇ Creators": CAT_STREAMS,
    "📺 ┇ البثوث المباشرة ｜ 𝗟𝗶𝘃𝗲 𝗦𝘁𝗿𝗲𝗮𝗺𝘀": CAT_STREAMS,
    "📺 ┇ 𝗟𝗶𝘃𝗲 𝗦𝘁𝗿𝗲𝗮𝗺𝗲𝗿𝘀": CAT_STREAMS,
    "📺 ┇ 𝗖𝗿𝗲𝗮𝘁𝗼𝗿𝘀": CAT_STREAMS,
    "⚔️ ┇ الكلان والبثوث ｜ 𝗖𝗹𝗮𝗻 & 𝗦𝘁𝗿𝗲𝗮𝗺𝘀": CAT_STREAMS,
    "💬 ┇ General": CAT_GENERAL,
    "💬 ┇ الساحة العامة ｜ 𝗚𝗲𝗻𝗲𝗿𝗮𝗹": CAT_GENERAL,
    "💬 ┇ 𝗚𝗲𝗻𝗲𝗿𝗮𝗹": CAT_GENERAL,
    "🌐 ┇ Community": CAT_COMMUNITY,
    "🎮 ┇ Gaming": CAT_GAMING,
    "🎮 ┇ ساحة الألعاب ｜ 𝗚𝗮𝗺𝗶𝗻𝗴 𝗛𝘂𝗯": CAT_GAMING,
    "🎮 ┇ الألعاب والصوت ｜ 𝗚𝗮𝗺𝗶𝗻𝗴 & 𝗩𝗼𝗶𝗰𝗲": CAT_GAMING,
    "🎮 ┇ 𝗚𝗮𝗺𝗶𝗻𝗴 & 𝗩𝗼𝗶𝗰𝗲": CAT_GAMING,
    "🛒 ┇ Market & Support": CAT_SHOP,
    "🛒 ┇ السوق والدعم ｜ 𝗠𝗮𝗿𝗸𝗲𝘁 & 𝗦𝘂𝗽𝗽𝗼𝗿𝘁": CAT_SHOP,
    "🛒 ┇ 𝗠𝗮𝗿𝗸𝗲𝘁 & 𝗦𝘂𝗽𝗽𝗼𝗿𝘁": CAT_SHOP,
    "🔐 ┇ Staff Ops": CAT_OPS,
    "🔐 ┇ غرفة العمليات ｜ 𝗦𝘁𝗮𝗳𝗳 𝗢𝗽𝘀": CAT_OPS,
    "🔐 ┇ 𝗦𝘁𝗮𝗳𝗳 𝗢𝗽𝘀": CAT_OPS,
    "🔇 ┇ AFK": CAT_AFK,
}
LEGACY_VOICE_CAT_NAME = "🎙️ ┇ الصوت والروومات ｜ 𝗩𝗼𝗶𝗰𝗲 𝗭𝗼𝗻𝗲"

LEGACY_VOICE_RENAMES = {
    "🔊・𝗩𝗼𝗶𝗰𝗲-صوتي-عام": "🔊・general-voice",
    "🔊・voice-صوتي-عام": "🔊・general-voice",
    "🔊・staff-voice-فويس-الإدارة": "🔊・staff-voice",
    "🔊・𝗦𝘁𝗮𝗳𝗳-𝗩𝗼𝗶𝗰𝗲-فويس-الإدارة": "🔊・staff-voice",
    "🔇・𝗔𝗙𝗞-غائب-مؤقتا": "🔇・الغياب",
    "🔇・afk-غائب-مؤقتا": "🔇・الغياب",
    "🔇・afk": "🔇・الغياب",
    "➕・𝗧𝗲𝗺𝗽-𝗩𝗼𝗶𝗰𝗲-اصنع-صوتك": "🎧・community-voice",
    "➕・create-room-اصنع-رومك": "🎧・community-voice",
    "➕・temp-voice-اصنع-صوتك": "🎧・community-voice",
    "➕・𝗝𝗼𝗶𝗻-𝗧𝗼-𝗣𝗹𝗮𝘆-ادخل-للعب": "🎧・gaming-lobby",
    "➕・join-to-play-ادخل-للعب": "🎧・gaming-lobby",
    "👥・الأعضاء ｜ 𝗠𝗲𝗺𝗯𝗲𝗿𝘀": "👥・الأعضاء",
    "👥・member-count": "👥・الأعضاء",
    "👥・الأعضاء | Members": "👥・الأعضاء",
}

# CAT_STREAMS موضع ترتيب لأقسام الصنّاع المنفصلة؛ لا يُنشأ كتصنيف أب عام.
LEGACY_STREAM_CATEGORY_PREFIXES = {
    CAT_STREAMS,
    "📺 ┇ 𝗟𝗶𝘃𝗲 𝗦𝘁𝗿𝗲𝗮𝗺𝘀",
}
MAIN_CATEGORIES = [
    CAT_GATEWAY, CAT_NEWS, CAT_STREAMS, CAT_GENERAL, CAT_COMMUNITY,
    CAT_GAMING, CAT_SHOP, CAT_OPS, CAT_AFK,
]

# Channel/category names are Arabic-only display names; bilingual guidance stays in ephemeral replies.
CH_RULES = "📜・القوانين"
CH_VERIFY = "✅・التحقق"
CH_WELCOME = "🎉・الترحيب"
CH_ROLES = "🎭・الرتب"
CH_TRAP = "🚨・لا-تكتب"         # آخر قناة في Gateway — اسم عربي فقط
CH_ANNOUNCE = "📢・الإعلانات"
CH_LEVELUP = "⭐・المستويات"
CH_CHAT = "💬・الدردشة-العامة"
CH_COMMANDS = "⌨️・الأوامر"
CH_INVITES = "🎟️・الدعوات"
CH_INTRO = "👋・التعارف"
CH_MEDIA = "🖼️・الوسائط"          # القناة المدمجة: صور + فيديوهات + لقطات الألعاب
CH_SMART_ROOM = "🏠・غرف-التجمع"   # لوحة الروومات الترفيهية (Hangout/Cinema) في قسم Community
CH_SUGGESTIONS = "💡・الاقتراحات"
# ⚔️ clan-chat أُلغيت ودمجت في general-chat (LEGACY_CHANNEL_RENAMES) — الثابت بقي للتعرف على القديمة فقط
CH_CLAN_CHAT = "⚔️・clan-chat"
# Legacy platform channels are recognized for safe migration only; not recreated.
CH_STREAM_YOUTUBE  = "🔴・youtube-live"
CH_STREAM_TWITCH   = "🟣・twitch-live"
CH_STREAM_KICK     = "🟢・kick-live"
CH_STREAM_TIKTOK   = "⚫・tiktok-live"
CH_STREAM_FACEBOOK = "🔵・facebook-live"
LEGACY_STREAM_PLATFORM_CHANNELS = [
    CH_STREAM_YOUTUBE, CH_STREAM_TWITCH, CH_STREAM_KICK,
    CH_STREAM_TIKTOK, CH_STREAM_FACEBOOK,
]
LEGACY_STREAM_ARCHIVE_CHANNEL_NAMES = {
    CH_STREAM_YOUTUBE: "🗄️・youtube-live-archive",
    CH_STREAM_TWITCH: "🗄️・twitch-live-archive",
    CH_STREAM_KICK: "🗄️・kick-live-archive",
    CH_STREAM_TIKTOK: "🗄️・tiktok-live-archive",
    CH_STREAM_FACEBOOK: "🗄️・facebook-live-archive",
}
STREAM_PLATFORM_CHANNELS = []

CH_AFK = "🔇・الغياب"
CH_SHOP = "🛒・المتجر"
CH_TICKETS = "🎫・تذاكر-الدعم"
CH_ADMIN = "🔐・شات-الطاقم"
CH_ADMIN_ROOMS = "🛠️・إدارة-الرومات"
CH_PUNISH_LOG = "🔨・سجل-العقوبات"
CH_SERVER_LOG = "👁️・سجل-السيرفر"
SETUP_CHANNEL = "🔧・الإعداد"
CH_STATS = "👥・الأعضاء"
# The sole room-creation entry is a text channel; gaming-lobby is ordinary voice.
CH_GAME_PLAY = "🎮・غرف-الألعاب"
GAM_CHAT = "💬・شات-الألعاب"
GAM_NEWS = "📰・أخبار-الألعاب"
GAM_FREE_GAMES = "🎁・الألعاب-المجانية"
# 🎬 gaming-clips دُمجت في media-hub — الثابت بقى اسمًا مستعارًا لتوافق المراجع القديمة
GAM_CLIPS = CH_MEDIA
GAM_LFG = GAM_CHAT

# Old names are aliases only. Setup renames the existing resource instead of
# creating a duplicate, preserving its channel ID and message history.
# المفاتيح القديمة تبقى كما هي حرفيًا (لأنها أسماء قنوات قديمة على ديسكورد)،
# والقيم الحالية تُبنى من الثوابت بعد تعريف كل القنوات.
_CHANNEL_RENAMES_BASE = {
    "🔴・𝗬𝗼𝘂𝗧𝘂𝗯𝗲-بثوث-يوتيوب": CH_STREAM_YOUTUBE,
    "🟣・𝗧𝘄𝗶𝘁𝗰𝗵-بثوث-تويتش": CH_STREAM_TWITCH,
    "🟢・𝗞𝗶𝗰𝗸-بثوث-كيك": CH_STREAM_KICK,
    "⚫・𝗧𝗶𝗸𝗧𝗼𝗸-بثوث-تيكتوك": CH_STREAM_TIKTOK,
    "🔵・𝗙𝗮𝗰𝗲𝗯𝗼𝗼𝗸-بثوث-فيسبوك": CH_STREAM_FACEBOOK,
    "🔴・𝗬𝗼𝘂𝗧𝘂𝗯𝗲-يوتيوب": CH_STREAM_YOUTUBE,
    "🟣・𝗧𝘄𝗶𝘁𝗰𝗵-تويتش": CH_STREAM_TWITCH,
    "🟢・𝗞𝗶𝗰𝗸-كيك": CH_STREAM_KICK,
    "⚫・𝗧𝗶𝗸𝗧𝗼𝗸-تيك-توك": CH_STREAM_TIKTOK,
    "🔵・𝗙𝗮𝗰𝗲𝗯𝗼𝗼𝗸-فيسبوك": CH_STREAM_FACEBOOK,
    "🔴・يوتيوب": CH_STREAM_YOUTUBE,
    "🟣・تويتش": CH_STREAM_TWITCH,
    "🟢・كيك": CH_STREAM_KICK,
    "⚫・تيك-توك": CH_STREAM_TIKTOK,
    "🔵・فيسبوك": CH_STREAM_FACEBOOK,
    # الجيل اللاتيني السابق (يُرقّى للاسم العربي)
    "📜・rules": CH_RULES,
    "✅・verify": CH_VERIFY,
    "🎉・welcome": CH_WELCOME,
    "🎭・roles": CH_ROLES,
    "🚨・do-not-type": CH_TRAP,
    "📢・announcements": CH_ANNOUNCE,
    "⭐・level-ups": CH_LEVELUP,
    "💬・general-chat": CH_CHAT,
    "⌨️・commands": CH_COMMANDS,
    "🎟️・invites": CH_INVITES,
    "👋・introductions": CH_INTRO,
    "🖼️・media-hub": CH_MEDIA,
    "🏠・hangout-rooms": CH_SMART_ROOM,
    "💡・suggestions": CH_SUGGESTIONS,
    "🛒・shop": CH_SHOP,
    "🎫・support-tickets": CH_TICKETS,
    "🔐・staff-chat": CH_ADMIN,
    "🛠️・manage-rooms": CH_ADMIN_ROOMS,
    "🔨・punishment-log": CH_PUNISH_LOG,
    "👁️・server-log": CH_SERVER_LOG,
    "🔇・afk": CH_AFK,
    "👥・member-count": CH_STATS,
    "🔧・setup": SETUP_CHANNEL,
    "📜・𝗥𝘂𝗹𝗲𝘀-القوانين": CH_RULES,
    "✅・𝗩𝗲𝗿𝗶𝗳𝘆-تفعيل-الحساب": CH_VERIFY,
    "🎉・𝗪𝗲𝗹𝗰𝗼𝗺𝗲-الترحيب": CH_WELCOME,
    "🎭・𝗥𝗼𝗹𝗲𝘀-الرتب": CH_ROLES,
    "🚨・𝗗𝗼𝗻𝘁-𝗧𝘆𝗽𝗲-لا-تكتب": CH_TRAP,
    "📢・𝗔𝗻𝗻𝗼𝘂𝗻𝗰𝗲𝗺𝗲𝗻𝘁𝘀-الإعلانات": CH_ANNOUNCE,
    "⭐・𝗟𝗲𝘃𝗲𝗹-𝗨𝗽𝘀-الترقيات": CH_LEVELUP,
    "💬・𝗚𝗲𝗻𝗲𝗿𝗮𝗹-𝗖𝗵𝗮𝘁-الشات-العام": CH_CHAT,
    "⌨️・𝗖𝗠𝗗-الأوامر": CH_COMMANDS,
    "⌨️・الأوامر-cmd": CH_COMMANDS,
    "🎟️・𝗜𝗻𝘃𝗶𝘁𝗲𝘀-الدعوات": CH_INVITES,
    "👋・𝗜𝗻𝘁𝗿𝗼-عرف-نفسك": CH_INTRO,
    "🖼️・𝗠𝗲𝗱𝗶𝗮-صور-وفيديو": CH_MEDIA,
    "💡・𝗦𝘂𝗴𝗴𝗲𝘀𝘁𝗶𝗼𝗻𝘀-الاقتراحات": CH_SUGGESTIONS,
    # دمج clan-chat في general-chat: /update يعيد تسمية القديمة فقط لو general-chat مش موجودة
    # (حفظ سجل الرسايل) — وإلا تبقى كما هي وتُسجل كملاحظة
    "⚔️・𝗖𝗹𝗮𝗻-𝗖𝗵𝗮𝘁-شات-الكلان": CH_CHAT,
    "⚔️・clan-chat": CH_CHAT,
    "🛒・𝗦𝗵𝗼𝗽-السوق": CH_SHOP,
    "🎫・𝗦𝘂𝗽𝗽𝗼𝗿𝘁-الدعم-والتذاكر": CH_TICKETS,
    "🔐・𝗦𝘁𝗮𝗳𝗳-𝗖𝗵𝗮𝘁-شات-الإدارة": CH_ADMIN,
    "🛠️・𝗠𝗮𝗻𝗮𝗴𝗲-𝗥𝗼𝗼𝗺𝘀-إدارة-الرومات": CH_ADMIN_ROOMS,
    "🔨・𝗣𝘂𝗻𝗶𝘀𝗵-𝗟𝗼𝗴-سجل-العقوبات": CH_PUNISH_LOG,
    "👁️・𝗦𝗲𝗿𝘃𝗲𝗿-𝗟𝗼𝗴-سجل-السيرفر": CH_SERVER_LOG,
    "🏠・𝗦𝗺𝗮𝗿𝘁-𝗥𝗼𝗼𝗺𝘀-روومات-ذكية": CH_SMART_ROOM,
    "🏠・room-panel-legacy": CH_SMART_ROOM,
    "🎮・𝗣𝗹𝗮𝘆-ابدأ-اللعب": CH_GAME_PLAY,
    "💬・𝗚𝗮𝗺𝗶𝗻𝗴-𝗖𝗵𝗮𝘁-شات-الألعاب": GAM_CHAT,
    "📰・𝗚𝗮𝗺𝗶𝗻𝗴-𝗡𝗲𝘄𝘀-أخبار-الألعاب": GAM_NEWS,
    "🎁・𝗙𝗿𝗲𝗲-𝗚𝗮𝗺𝗲𝘀-ألعاب-مجانية": GAM_FREE_GAMES,
    # دمج gaming-clips في media-hub: إعادة تسمية فقط لو media-hub مش موجودة
    "🎬・𝗖𝗹𝗶𝗽𝘀-لقطات-الألعاب": CH_MEDIA,
    "🎬・gaming-clips": CH_MEDIA,
}

# ── الفويس الثابت أُلغي نهائيًا (صوت عند الطلب فقط) ──
# الأسماء التالية بقيت كثوابت تعرّف لتنظيف القنوات القديمة من السيرفرات الحية في /update:
# general-voice / community-voice / gaming-lobby / staff-voice تُحذف تلقائيًا ويبقى AFK + الروومات الديناميكية
CH_VOICE_MAIN = "🔊・general-voice"
CH_TEMP_VOICE = "🎧・community-voice"
CH_GAME_JOIN = "🎧・gaming-lobby"
CH_ADMIN_VOICE = "🔊・staff-voice"
STATS_INTERVAL = 900           # إصلاح M11: كل 15 دقيقة بدل 6 — المسح الكامل للأعضاء أثقل من اللازم،
                                   # ولا يزال تحت حد ديسكورد (تعديلان/10د) وبعيدًا عنه

# ══════════════════════ أنظمة التنشيط ══════════════════════
LEVEL_XP_FACTOR = 100         # إجمالي XP للمستوى n = 100 × n²
INTRO_XP_BONUS = 50            # مكافأة أول تعريف في روم كسر الجليد
DAILY_BASE_XP = 30             # مكافأة /daily اليومية: الأساس
DAILY_STEP_XP = 15             # +15 خبرة لكل يوم متواصل (الستريك)
DAILY_MAX_XP = 150             # سقف المكافأة اليومية

# رانكات /team (البحث عن فريق) — (أيقونة، الاسم)
LFG_RANKS = [
    ("🔥", "محترف"), ("🎯", "متوسط"),
    ("🌱", "مبتدئ"), ("🎲", "أي مستوى"),
]

# ── الروومات الذكية (Smart Rooms) — رومات مؤقتة كاملة تتولد بالضغطة ──
# CH_SMART_ROOM (hangout-rooms) معرّف فوق مع ثوابت القنوات
SMART_EMPTY_GRACE = 10     # ثواني بعد ما الفويس يفضى ← حذف تلقائي (على طول تقريبًا)
SMART_MIN_LIFE = 90        # روم محدش دخل فويسها خالص بتتحذف بعد كده (ضد المهجور)
SMART_COOLDOWN = 45        # ثواني بين كل إنشاء وآخر لنفس العضو
SMART_MAX_PER_OWNER = 1    # روم واحدة نشطة لكل صاحب
SMART_MAX_ACTIVE = 12      # أقصى رومات ذكية نشطة في السيرفر
SMART_GAME_SQUADS = {      # حد السكواد التلقائي لكل لعبة (0 = بلا حدود)
    "Valorant": 5, "PUBG Mobile": 4, "Call of Duty": 4, "GTA V": 8,
    "EA Sports FC": 2, "Fortnite": 4, "Free Fire": 4, "Minecraft": 8,
    "Rocket League": 3, "League of Legends": 5,
    # توافق مع أسماء قديمة في قاعدة البيانات إن وُجدت
    "VALORANT": 5, "PUBG MOBILE": 4, "CALL OF DUTY": 4,
    "EA SPORTS FC": 2, "FORTNITE": 4, "FREE FIRE": 4, "MINECRAFT": 8,
    "ROCKET LEAGUE": 3, "LEAGUE OF LEGENDS": 5,
}
SMART_HANGOUT = ("💬", "دردشة")   # (أيقونة، الاسم العربي — الاسم الظاهر عربي فقط)
SMART_CINEMA = ("🎬", "سينما")

# فلاتر لطيفة (مسح فقط بدون كتم)
CAPS_MAX_RATIO = 0.72          # أكتر من72% حروف لاتينية كبيرة
CAPS_MIN_LEN = 14
EMOJI_MAX = 12                 # أكتر من12 إيموجي في رسالة


# ══════════════ الخطة المعتمدة: توزيع القنوات الثابتة (26) على الأقسام ══════════════
# مصدر واحد للحقيقة (single source of truth) يستخدمه /setup و /update والتدقيق النهائي والاختبارات.
# الترتيب داخل كل قائمة = ترتيب القنوات داخل القسم.
# 💬 General = القنوات العامة للأعضاء (شات/أوامر/دعوات/تعريف/ميديا/اقتراحات/العدّاد)
# 🌐 Community = مدخلا إنشاء الروومات فقط — كل الروومات الديناميكية (ألعاب + ترفيه) تتولد هنا
# 🎮 Gaming = قنوات نصية ثابتة فقط
CATEGORY_CHANNEL_PLAN = {
    CAT_GATEWAY: [CH_RULES, CH_VERIFY, CH_WELCOME, CH_ROLES, CH_TRAP],
    CAT_NEWS: [CH_ANNOUNCE, CH_LEVELUP],
    CAT_GENERAL: [CH_CHAT, CH_COMMANDS, CH_INVITES, CH_INTRO, CH_MEDIA, CH_SUGGESTIONS, CH_STATS],
    CAT_COMMUNITY: [CH_GAME_PLAY, CH_SMART_ROOM],
    CAT_GAMING: [GAM_CHAT, GAM_NEWS, GAM_FREE_GAMES],
    CAT_SHOP: [CH_TICKETS, CH_SHOP],
    CAT_OPS: [CH_ADMIN, CH_ADMIN_ROOMS, CH_PUNISH_LOG, CH_SERVER_LOG],
    CAT_AFK: [CH_AFK],
}
# القنوات الصوتية الثابتة داخل الخطة (الباقي نصي)
PLAN_VOICE_CHANNELS = (CH_STATS, CH_AFK)

# GamerPower مصدر اكتشاف فقط؛ تُنشر العروض عند التحقق من رابط متجر رسمي معروف.
FREE_GAMES_API_URL = "https://www.gamerpower.com/api/giveaways"
FREE_GAMES_POLL_INTERVAL = 15 * 60  # طلب واحد كل 15 دقيقة؛ أقل بكثير من حد 10 طلبات/ثانية.
FREE_GAMES_MAX_POSTS_PER_PASS = 3   # يحدّ من دفعة الإعلانات عند عودة البوت بعد انقطاع.

# ── روومات الألعاب الذكية عند الطلب (Dynamic Game Rooms — Voice + Built-in Chat) ──
GAME_ROOM_EMPTY_GRACE = 10     # مهلة 10 ثوانٍ احتياطي بعد خروج آخر لاعب قبل الحذف التلقائي
GAME_ROOM_ABANDON_LIFE = 90    # حذف الروم لو محدش دخلها خالص خلال 90 ثانية
GAME_ROOM_COOLDOWN = 15        # ثواني بين كل إنشاء وآخر لنفس العضو
GAME_ROOM_KNOCK_COOLDOWN = 45  # كولداون الاستئذان (Knock) ضد السبام
GAME_ROOM_CALL_COOLDOWN = 300  # كولداون زر «📣 نادي لاعبين» (5 دقائق لمنع سبام الإعلانات)
GAME_ROOM_RENAME_WINDOW = 600  # نافذة حد ديسكورد لتغيير الأسماء (10 دقائق)
GAME_ROOM_RENAME_MAX = 2       # أقصى تعديلين للاسم خلال 10 دقائق
GAME_ROOM_MAX_PER_OWNER = 1    # غرفة واحدة نشطة باسم كل مالك عبر الأنظمة
GAME_ROOM_MAX_ACTIVE = 400     # سقف تطبيقي واسع؛ يُحترم أيضًا حد قنوات السيرفر
DISCORD_GUILD_CHANNEL_LIMIT = 500
GAME_ROOM_CHANNEL_RESERVE = 25  # اترك مساحة للقنوات الإدارية/الخدمية
# (icon, mode, description, limit [None=game team size; 1+=fixed team size], locked by default)
GAME_ROOM_MODES = {
    "general": ("🌐", "عام", "عام ومفتوح للانضمام ضمن حد فريق اللعبة", None, False),
    "squad":   ("⚔️", "سكواد",   "سكواد — بعدد اللعبة", None, False),
    "trio":    ("🔺", "تريو",    "تريو — 3 لاعبين", 3, False),
    "duo":     ("✌️", "ديو",     "ديو — لاعبين فقط", 2, False),
    "solo":    ("🧍", "سولو",    "سولو — لاعب واحد", 1, True),
}
GAME_ROOM_STATUS_PRESETS = [
    ("🎯", "رانك • محتاجين لاعبين"),
    ("🔥", "لعب ودي • الكل مرحّب"),
    ("🔇", "سولو • تركيز"),
    ("🎙️", "مايك إجباري"),
    ("🏆", "تدريب ومنافسة"),
]
# أنشطة ديسكورد الجماعية داخل الفويس (آمنة تمامًا بدون أي ألعاب قمار)
VOICE_ACTIVITIES = [
    ("youtube", "📺", "مشاهدة YouTube معًا", 880218394199220334),
    ("gartic",  "🎨", "Gartic Phone",           1007373802981822582),
    ("chess",   "♟️", "شطرنج في الحديقة",      832012774040141894),
    ("sketch",  "✏️", "رسم متبادل",           902271654783242291),
    ("putt",    "⛳", "Putt Party",             945737671223967745),
    ("letter",  "🔤", "Letter League",          879863686565621790),
]
# مطابقة أسماء الألعاب من نشاط ديسكورد (Presence) مع ألعاب السيرفر بأسمائها الواقعية
GAME_ACTIVITY_ALIASES = {
    "valorant": ("🎯", "Valorant"),
    "pubg": ("🪖", "PUBG Mobile"),
    "pubg mobile": ("🪖", "PUBG Mobile"),
    "pubg: battlegrounds": ("🪖", "PUBG Mobile"),
    "call of duty": ("💣", "Call of Duty"),
    "warzone": ("💣", "Call of Duty"),
    "grand theft auto v": ("🚗", "GTA V"),
    "gta v": ("🚗", "GTA V"),
    "fivem": ("🚗", "GTA V"),
    "ea sports fc": ("⚽", "EA Sports FC"),
    "fc 24": ("⚽", "EA Sports FC"),
    "fc 25": ("⚽", "EA Sports FC"),
    "fc 26": ("⚽", "EA Sports FC"),
    "fifa": ("⚽", "EA Sports FC"),
    "fortnite": ("🛡️", "Fortnite"),
    "free fire": ("🔥", "Free Fire"),
    "minecraft": ("⛏️", "Minecraft"),
    "rocket league": ("🚀", "Rocket League"),
    "league of legends": ("🐉", "League of Legends"),
    "counter-strike 2": ("🔫", "CS2"),
    "counter-strike": ("🔫", "CS2"),
    "cs2": ("🔫", "CS2"),
    "apex legends": ("🦅", "Apex Legends"),
    "overwatch 2": ("🦾", "Overwatch 2"),
    "roblox": ("🧱", "Roblox"),
}
# Channels in optional per-game categories.
GCH_CHAT = "💬・شات-اللعبة"
GCH_LFG = GCH_CHAT
GCH_CLIPS = "🎬・لقطات-اللعبة"
GAME_SECTIONS_SEPARATE = False

# Creator-section channels.
SCH_LIVE = "🔴・البث"
SCH_YT = "🎬・الفيديوهات"
SCH_FANS = "💬・شات-المعجبين"
SCH_IDEAS = "📋・أفكار-المحتوى"

# خريطة الترقية للقنوات القديمة إلى الأسماء الحالية (تُطبَّق في /setup فقط عند غياب الهدف)
LEGACY_CHANNEL_RENAMES = {
    **_CHANNEL_RENAMES_BASE,
    "🎮・game-rooms": CH_GAME_PLAY,
    "🎮・create-room-اعمل-روم": CH_SMART_ROOM,
    "💬・gaming-chat": GAM_CHAT,
    "📰・gaming-news": GAM_NEWS,
    "🎁・free-games": GAM_FREE_GAMES,
    "💬・game-chat": GCH_CHAT,
    "🎬・game-clips": GCH_CLIPS,
    "🔴・live": SCH_LIVE,
    "🎬・videos": SCH_YT,
    "💬・fans-chat": SCH_FANS,
    "📋・content-ideas": SCH_IDEAS,
}

# ══════════════════════ المواصفات (Topic + Slowmode) — نص عربي واحد بلا تكرار إنجليزي ══════════════════════
CHANNEL_SPECS = {
    CH_TRAP:     ("🚨 قناة تنبيه أمني: لا تكتب هنا. الرسالة تُحذف ويُطبّق كتم تلقائي لمدة 7 أيام. إذا دخلت بالخطأ، غادر القناة.", 0),
    CH_RULES:    ("📜 قوانين السيرفر بالعربي والإنجليزي — اقرؤها قبل أي شيء ثم اضغط زر الإقرار.", 0),
    CH_VERIFY:   ("✅ اضغط زر التفعيل واكتب كود التحقق الظاهر في الصورة.", 0),
    CH_WELCOME:  ("🎉 أهلاً بالأعضاء الجدد — بطاقة الترحيب تظهر هنا لكل عضو جديد.", 0),
    CH_ANNOUNCE: ("📢 أخبار وإعلانات السيرفر الرسمية — للقراءة فقط.", 0),
    CH_ROLES:    ("🎭 اختر جنسيتك، ألعابك، إشعاراتك، أو صانع المحتوى المفضل من القوائم أدناه.", 0),
    CH_CHAT:     ("💬 ساحة العرض العامة — القراءة للجميع والكتابة للإدارة والبوت؛ الدردشة داخل الغرف المؤقتة.", 3),
    CH_COMMANDS: ("⌨️ روم أوامر البوت للأعضاء فقط (/profile /invites /daily /quests /leaderboard /cosmetics /when /help) — الرسائل النصية العادية تُحذف تلقائيًا.", 3),
    CH_INVITES:  ("🎟️ بوابة الدعوات الشخصية — استخرج رابطك الدائم وبطاقة دعوتك المصممة حسب رتبتك وتابع عدد من دعوتهم تلقائيًا.", 0),
    CH_MEDIA:    ("🖼️ معرض الميديا — العرض للجميع والرفع للإدارة؛ شارك لقطاتك داخل الغرف المؤقتة.", 5),
    CH_SUGGESTIONS: ("💡 اضغط زر «قدّم اقتراحًا» أسفل الروم — يتحول تلقائيًا لكارت تصويت.", 10),
    CH_INTRO:    ("👋 عرّف نفسك (+50 XP لأول تعريف!) — اضغط زر التعريف لفتح النموذج والبوت ينشر بطاقتك.", 10),
    CH_LEVELUP:  ("⭐ روم الترقيات والإنجازات — للقراءة فقط • الرتب التلقائية عند المستويات 5 و10 و18 و30.", 0),
    CH_SMART_ROOM: ("🏠 رومات ترفيهية عند الطلب: دردشة وسينما وأجواء هادئة — الروم بتتولد بالضغطة وبتتقفل تلقائيًا.", 0),
    CH_SHOP:     ("🛒 حماية المتجر المزدوجة: العرض للفل 5+ فقط والصفقات داخل تذكرة صفقة — النصب = حظر.", 0),
    CH_TICKETS:  ("🎫 افتح تذكرة دعم أو تقديم ستريمر/بنات أو تذكرة صفقة متجر.", 0),
    CH_ADMIN:    ("🔐 غرفة العمليات وشات الإدارة — دليل الأوامر الإدارية ومصفوفة الحماية مثبّتان هنا.", 0),
    CH_ADMIN_ROOMS: ("🛠️ لوحة الإدارة: إنشاء أو تعديل أو حذف أي روم وتنسيق محتواها تلقائيًا.", 0),
    CH_PUNISH_LOG: ("🔨 كل عقوبة تتسجل هنا.", 0),
    CH_SERVER_LOG: ("👁️ دخول وخروج وتعديل وحذف الرسايل.", 0),
    CH_AFK:      ("🔇 غرفة الغائبين مؤقتًا — يتحول هنا تلقائيًا بعد 15 دقيقة سكون.", 0),
    CH_GAME_PLAY: ("🎮 اختر لعبتك وحجم الفريق والاسم (اللعبة أو المالك). كل فريق له قناة صوت منفصلة بحد أعضاء واضح.", 0),
    GAM_CHAT:    ("💬 شات الألعاب العام — كل الألعاب في مكان واحد.", 3),
    GAM_NEWS:    ("📰 قناة ثابتة لأخبار الألعاب والتحديثات — للقراءة فقط.", 0),
    GAM_FREE_GAMES: ("🎁 عروض ألعاب مجانية جديدة مع صور وروابط المطالبة — للقراءة فقط.", 0),
    GCH_CHAT:    ("💬 شات اللعبة — الاحترام أولًا.", 3),
    GCH_CLIPS:   ("🎬 لقطات وفيديوهات فقط — النص الفاضي يُحذف.", 5),
    SCH_LIVE:    ("🔴 إشعارات البث المباشر — للستريمر فقط.", 0),
    SCH_YT:      ("🎬 فيديوهات يوتيوب الجديدة — للستريمر فقط.", 0),
    SCH_FANS:    ("💬 شات المتابعين — احترام الجميع مطلوب.", 5),
    SCH_IDEAS:   ("📋 اقتراحات وأفكار المتابعين للمحتوى القادم.", 10),
}


def format_channel_topic(topic: str | None) -> str | None:
    """يضبط اتجاه وصف القناة العربي فقط (بلا تقسيم لغوي)."""
    if not topic:
        return topic
    return bidi_fix(topic)


# كل إعدادات القنوات تستخدم وصفًا عربيًا واحديًا باتجاه مضبوط، في /setup وأي إصلاح لاحق.
CHANNEL_SPECS = {
    name: (format_channel_topic(topic), slowmode)
    for name, (topic, slowmode) in CHANNEL_SPECS.items()
}

# الرومات اللي الأعضاء العاديين بيقراوها بس (الكتابة للإدارة العليا/أزرار البوت فقط)
READONLY_CHANNELS = [
    CH_RULES, CH_WELCOME, CH_ROLES, CH_GAME_PLAY,
    CH_SHOP, CH_TICKETS, CH_SMART_ROOM, CH_ANNOUNCE, CH_LEVELUP,
    GAM_NEWS, GAM_FREE_GAMES,
]

# رومات عامة لازم صلاحياتها تجي من القسم مباشرة (مفيش channel-level
# overwrites للأعضاء) — /fixperms بيشيل أي قفل غربي بيقع عليها
# ══════════════════════ نظام الدعوات الشخصي المخصّص حسب الرتب (🎟️・𝗜𝗻𝘃𝗶𝘁𝗲𝘀-الدعوات) ══════════════════════
# لكل رتبة ثيم وصورة بطاقة دعوة خاصة وكلام ترحيبي جميل ومميزات ومكافآت خاصة!
INVITE_TIERS = {
    "founder": {
        "emoji": "👑",
        "label_ar": "المؤسس الملكي",
        "label_en": "ROYAL FOUNDER",
        "badge_en": "ROYAL FOUNDER INVITATION",
        "badge_ar": "دعوة المؤسس الملكي",
        "color": 0xFFD700,
        "rgb": (255, 215, 0),
        "accent2": (255, 140, 30),
        "title_tpl": "👑 دعوة ملكية خاصة من المؤسس {name}",
        "msg_ar": "تشرّفنا بدعوة ملكية مباشرة من مؤسس العائلة {name} — مكانك محجوز في قلب Clan of Brothers، نوّرت البيت يا أسطورة 👑🔥",
        "msg_en": "An exclusive Royal Founder invitation from {name} — welcome to the heart of Clan of Brothers!",
        "perks_ar": "👑 بطاقة دعوة ملكية ذهبية • ترحيب ملكي ذهبي لضيوفك • +120 XP لكل دعوة حقيقية",
        "xp": 120,
    },
    "staff": {
        "emoji": "🛡️",
        "label_ar": "طاقم الإدارة",
        "label_en": "OFFICIAL STAFF",
        "badge_en": "OFFICIAL STAFF INVITATION",
        "badge_ar": "دعوة رسمية من الإدارة",
        "color": 0xE74C3C,
        "rgb": (239, 68, 68),
        "accent2": (255, 148, 130),
        "title_tpl": "🛡️ دعوة رسمية معتمدة من الإدارة — {name}",
        "msg_ar": "دعوة رسمية معتمدة من {name} ضمن طاقم إدارة Clan of Brothers — أهلاً بك في مجتمع راقٍ ومنظّم ومحمي بأعلى مستوى 🛡️✨",
        "msg_en": "An official verified Staff invitation from {name} — welcome to Clan of Brothers!",
        "perks_ar": "🛡️ بطاقة إدارية قرمزية فاخرة • ترحيب معتمد من الإدارة لضيوفك • +100 XP لكل دعوة حقيقية",
        "xp": 100,
    },
    "streamer": {
        "emoji": "🎥",
        "label_ar": "صانع محتوى · ستريمر",
        "label_en": "OFFICIAL STREAMER",
        "badge_en": "CREATOR & STREAMER VIP INVITE",
        "badge_ar": "دعوة ستريمر VIP",
        "color": 0xA855F7,
        "rgb": (168, 85, 247),
        "accent2": (255, 46, 99),
        "title_tpl": "🎥 دعوة خاصة من الستريمر {name}",
        "msg_ar": "أهلاً بيك يا بطل! دي دعوة خاصة من صانع المحتوى {name} — انضم لمجتمعنا وشاركنا البثوث المباشرة والفعاليات واللعب سوا 🎥🔥",
        "msg_en": "A special Creator invitation from {name} — join the streams, squads, and live events!",
        "perks_ar": "🎥 بطاقة ستريمر بنفسجية نيون • بطاقة ترحيب ستريمر لمتابعيك • +100 XP لكل دعوة حقيقية",
        "xp": 100,
    },
    "vip": {
        "emoji": "💎",
        "label_ar": "نخبة VIP",
        "label_en": "EXCLUSIVE VIP",
        "badge_en": "EXCLUSIVE VIP INVITATION",
        "badge_ar": "دعوة VIP حصرية",
        "color": 0x00E5FF,
        "rgb": (0, 229, 255),
        "accent2": (255, 209, 102),
        "title_tpl": "💎 دعوة VIP حصرية من {name}",
        "msg_ar": "دعوة حصرية من أحد نخبة VIP في Clan of Brothers ({name}) — استعد لتجربة مجتمع راقٍ وأجواء استثنائية 💎✨",
        "msg_en": "An exclusive VIP invitation from {name} — step into the elite Clan of Brothers community!",
        "perks_ar": "💎 بطاقة VIP ألماسية حصرية • بطاقة ترحيب VIP لضيوفك • +100 XP لكل دعوة حقيقية",
        "xp": 100,
    },
    "ladies": {
        "emoji": "🌸",
        "label_ar": "أميرات الكلان",
        "label_en": "ROYAL LADIES",
        "badge_en": "SPECIAL ROYAL ROSE INVITE",
        "badge_ar": "دعوة الوردة الملكية",
        "color": 0xFF69B4,
        "rgb": (255, 105, 180),
        "accent2": (255, 194, 226),
        "title_tpl": "🌸 دعوة خاصة ولطيفة من {name}",
        "msg_ar": "أهلاً بكِ بكل ود! دعوة خاصة من {name} للانضمام لمجتمع Clan of Brothers الراقي والآمن — نوّرتِ العائلة 🌸💖",
        "msg_en": "A warm Royal Rose invitation from {name} — welcome to our friendly Clan of Brothers community!",
        "perks_ar": "🌸 بطاقة روز-جولد وردية ملكية • ترحيب وردي أنيق لضيوفك • +85 XP لكل دعوة حقيقية",
        "xp": 85,
    },
    "clan": {
        "emoji": "🔥",
        "label_ar": "أخوة الكلان",
        "label_en": "CLAN BROTHER",
        "badge_en": "CLAN WARRIOR INVITATION",
        "badge_ar": "دعوة محارب الكلان",
        "color": 0xFF4D2E,
        "rgb": (255, 77, 46),
        "accent2": (255, 179, 71),
        "title_tpl": "🔥 دعوة قتالية من أخوة الكلان — {name}",
        "msg_ar": "دعوة مباشرة من المحارب {name} في Clan of Brothers — جهّز سكوادك وانضم لصفوفنا في الساحة 🔥⚔️",
        "msg_en": "A Clan Warrior invitation from {name} — squad up and enter the arena!",
        "perks_ar": "🔥 بطاقة كلان نارية فخمة • ترحيب كلان لضيوفك • +80 XP لكل دعوة حقيقية",
        "xp": 80,
    },
    "legend": {
        "emoji": "🌟",
        "label_ar": "أسطورة السيرفر",
        "label_en": "SERVER LEGEND",
        "badge_en": "LEGEND TIER INVITATION",
        "badge_ar": "دعوة أسطورة السيرفر",
        "color": 0xF59E0B,
        "rgb": (245, 158, 11),
        "accent2": (254, 240, 138),
        "title_tpl": "🌟 دعوة من أسطورة السيرفر — {name}",
        "msg_ar": "دعوة خاصة من أحد أساطير Clan of Brothers ({name}) — خطوتك الأولى معنا تبدأ بقوة وتألق 🌟⚡",
        "msg_en": "A Legend Tier invitation from {name} — your journey starts strong!",
        "perks_ar": "🌟 بطاقة أسطورية ذهبية • ترحيب مميز لضيوفك • +80 XP لكل دعوة حقيقية",
        "xp": 80,
    },
    "brother": {
        "emoji": "🦁",
        "label_ar": "من الإخوة · متفاعل",
        "label_en": "BROTHERHOOD",
        "badge_en": "BROTHERHOOD INVITATION",
        "badge_ar": "دعوة الأخوية",
        "color": 0x38BDF8,
        "rgb": (56, 189, 248),
        "accent2": (255, 138, 43),
        "title_tpl": "🦁 دعوة أخوية خاصة من {name}",
        "msg_ar": "أخوك {name} بيدعوك تنضم لعيلة Clan of Brothers — شات، ألعاب، سهرات، وصحبة جدعة 🦁🔥",
        "msg_en": "A Brotherhood invitation from {name} — come hang out, game, and enjoy the vibes!",
        "perks_ar": "🦁 بطاقة أخوية نيون أزرق×برتقالي • +65 XP لكل دعوة حقيقية",
        "xp": 65,
    },
    "member": {
        "emoji": "🎟️",
        "label_ar": "عضو Clan of Brothers",
        "label_en": "OFFICIAL MEMBER",
        "badge_en": "OFFICIAL MEMBER INVITATION",
        "badge_ar": "دعوة عضو رسمي",
        "color": 0xFF8A2B,
        "rgb": (255, 138, 43),
        "accent2": (255, 209, 102),
        "title_tpl": "🎟️ دعوة خاصة من {name}",
        "msg_ar": "دعوة خاصة من {name} للانضمام إلى سيرفر Clan of Brothers — البيت بيتك، نوّرتنا مقدّمًا 🎮🔥",
        "msg_en": "A personal invitation from {name} to join Clan of Brothers — welcome home!",
        "perks_ar": "🎟️ بطاقة دعوة شخصية رسمية باسمك ورابطك الدائم • +50 XP لكل دعوة حقيقية",
        "xp": 50,
    },
}

# مكافآت أهداف الدعوات التلقائية: (عدد الدعوات الحقيقية، مكافأة XP إضافية، اللقب)
INVITE_MILESTONES = [
    (5, 300, "🌟 سفير الدعوات"),
    (15, 900, "🔥 قائد الاستقطاب"),
    (30, 2000, "👑 أسطورة الدعوات"),
]
INVITE_MIN_ACCOUNT_AGE_DAYS = 3   # حماية ضد الحسابات الوهمية الفورية

# خيارات مدة رابط الدعوة (الافتراضي والمرجّح دائمًا: permanent — دائم لا ينتهي وبلا حد استخدامات)
# key -> (max_age_sec, max_uses, label_ar, label_en, short_card_en, short_card_ar)
INVITE_DURATION_OPTIONS = {
    "permanent": (
        0, 0,
        "♾️ دائم لا ينتهي • استخدامات بلا حدود (موصى به)",
        "♾️ Permanent (Never Expires • Unlimited Uses — Recommended)",
        "PERMANENT • NEVER EXPIRES • UNLIMITED",
        "دائم • بلا انتهاء • استخدامات بلا حدود",
    ),
    "7d": (
        7 * 86400, 0,
        "⏳ مؤقت — صالح لمدة 7 أيام (استخدامات مفتوحة)",
        "⏳ Temporary — Valid for 7 Days (Unlimited Uses)",
        "VALID FOR 7 DAYS • UNLIMITED USES",
        "صالح 7 أيام • استخدامات مفتوحة",
    ),
    "24h": (
        24 * 3600, 0,
        "⏳ مؤقت — صالح لمدة 24 ساعة (استخدامات مفتوحة)",
        "⏳ Temporary — Valid for 24 Hours (Unlimited Uses)",
        "VALID FOR 24 HOURS • UNLIMITED USES",
        "صالح 24 ساعة • استخدامات مفتوحة",
    ),
    "1h": (
        3600, 0,
        "⏱️ مؤقت — صالح لمدة ساعة واحدة فقط",
        "⏱️ Temporary — Valid for 1 Hour Only",
        "VALID FOR 1 HOUR ONLY",
        "صالح ساعة واحدة فقط",
    ),
    "1use": (
        24 * 3600, 1,
        "🎟️ مؤقت — استخدام واحد فقط (خلال 24 ساعة)",
        "🎟️ Single-Use Link — 1 Person Only (24h)",
        "SINGLE USE (1 PERSON) • 24H",
        "استخدام واحد فقط • خلال 24 ساعة",
    ),
}

# خريطة المواصفات لكل روم: (الوصف، السلو مود بالثواني)
INHERIT_CHANNELS = [CH_CHAT, CH_COMMANDS, CH_INTRO, CH_SUGGESTIONS, GAM_CHAT]

# ══════════════════════ إعدادات المنظومة (Auto-Shield) ══════════════════════
TRAP_TIMEOUT_DAYS = 7

SPAM_RATE_COUNT = 5          # 5 رسايل
SPAM_RATE_WINDOW = 4.0       # في 4 ثوانٍ
SPAM_DUP_COUNT = 3           # نفس الرسالة 3 مرات
CROSS_CH_SPAM_COUNT = 3      # نفس الرسالة في 3 قنوات مختلفة
CROSS_CH_SPAM_WINDOW = 20.0  # خلال 20 ثانية (حساب مخترق ينشر في كل الرومات)
SPAM_MAX_LINES = 18          # أقصى عدد سطور في رسالة واحدة للعضو العادي (منع إغراق الشات)
SPAM_MAX_CHARS = 1400        # أقصى عدد حروف لرسالة عادية (منع جدران النص)
SPAM_MENTION_MAX_ALLOWED = 3 # أقصى عدد منشن مسموح به في الرسالة الواحدة (3 أشخاص بالكتير)
SPAM_MENTION_COUNT = 4       # 4 منشن فأكثر (تجاوز الحد 3) = سبام وحذف فوري
SPAM_FIRST_TIMEOUT_MIN = 60  # [سلّم إغراق الشات النصي] كتم ساعة للمخالفة الثانية
# [سلّم الرسائل المشبوهة/السبام — قرار المالك] timeout متصاعد بدل الحظر الفوري:
# المخالفة الأولى → كتم 10 دقايق، الثانية → كتم ساعة، الثالثة → حظر نهائي.
# العدّاد محفوظ في قاعدة البيانات (profanity_strikes) ويُصفّر تلقائيًا بعد 7 أيام التزام.
SPAM_LADDER_MIN = (10, 60)   # (الأولى، الثانية) بالدقايق
SPAM_BAN_STRIKE = 3          # المخالفة الثالثة: حظر + مسح رسايله

# النطاقات والامتدادات المسموحة للروابط داخل قنوات الميديا واللقطات (لمنع سبام الروابط الغريبة)
MEDIA_ALLOWED_DOMAINS = (
    "youtube.com", "youtu.be", "m.youtube.com",
    "twitch.tv", "clips.twitch.tv",
    "kick.com",
    "tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "medal.tv", "outplayed.tv", "streamable.com",
    "imgur.com", "i.imgur.com", "tenor.com", "media.tenor.com",
    "giphy.com", "media.giphy.com", "gfycat.com",
    "cdn.discordapp.com", "media.discordapp.net",
    "pbs.twimg.com", "i.redd.it", "v.redd.it", "cdn.bsky.app",
    "steamuserimages-a.akamaihd.net",
    "instagram.com", "fb.watch", "facebook.com", "x.com", "twitter.com",
)
MEDIA_ALLOWED_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".mov", ".webm", ".mkv",
)

MASS_SPAM_ATTACKERS = 3      # 3 مهاجمين مختلفين
MASS_SPAM_WINDOW = 15.0      # خلال 15 ثانية → وضع طوارئ
LOCKDOWN_RELEASE_SECONDS = 900   # مراقب الطوارئ: 15 دقيقة هدوء تام = فك تلقائي

JOIN_RAID_COUNT = 6          # 6 حسابات
JOIN_RAID_WINDOW = 15.0      # خلال 15 ثانية → طوارئ + كتم المشبوهين مؤقتًا
MIN_ACCOUNT_AGE_DAYS = 7     # حساب أقل من 7 أيام = مشبوه أثناء الطوارئ
# إصلاح C1/H2: كتم مؤقت بدل الحظر الدائم — الحساب الجديد قد يكون عضوًا شرعيًا خلال فترة إعلان
JOIN_RAID_TIMEOUT_HOURS = 24     # كتم مؤقت للحسابات الجديدة داخل الموجة وأثناء الطوارئ (مراجعة بشرية)

ANTINUKE_OPS = 2             # عمليتان تدميريتان للبنية (حذف قناة/رتبة/ويب هوك/إضافة بوت)
ANTINUKE_WINDOW = 30         # خلال 30 ثانية → سحب كل الرتب فورًا + تايم آوت 7 أيام + DM للمالك
ANTINUKE_MOD_OPS = 5         # 5 عمليات طرد/حظر يدوية متتالية (حماية ضد Mass Kick/Ban بدون تعطيل الإدارة)
ANTINUKE_MOD_WINDOW = 60     # خلال 60 ثانية → سحب كل الرتب فورًا + تايم آوت 7 أيام + DM للمالك
NUKE_TIMEOUT_DAYS = 7        # مدة تايم آوت الـ Anti-Nuke

INVITE_REPEAT_WINDOW = 3600  # تكرار رابط دعوة خلال ساعة → تايم آوت 24 ساعة
INVITE_TIMEOUT_HOURS = 24

# إصلاح H3: استجابة متدرجة لروابط الاحتيال (حذف+تحذير → كتم → حظر) بدل حظر دائم فوري
SCAM_REPEAT_WINDOW = 7 * 86400   # ذاكرة المخالفات أسبوع كامل لتصعيد الاستجابة
SCAM_TIMEOUT_HOURS = 24          # كتم المخالفة الثانية

LIVE_COOLDOWN_SECONDS = 4 * 3600     # إعلان يدوي مستقل لكل منصة عبر لوحة /creator

# ── كشف البث التلقائي (مجّاني — بدون أي API keys) ──
STREAM_TICK = 60                     # المهمة كل كام ثانية
POLL_EVERY = {                       # كل منصة تتسأل كل كام ثانية
    "youtube": 60, "twitch": 90, "kick": 90,
    "tiktok": 180, "facebook": 300,
}
PLATFORM_META = {                    # (إيموجي، الاسم)
    "youtube":  ("🔴", "YouTube"),
    "kick":     ("🟢", "Kick"),
    "tiktok":   ("⚫", "TikTok"),
    "facebook": ("🔵", "Facebook"),
    "twitch":   ("🟣", "Twitch"),
}
PLATFORM_COLORS = {                  # ألوان كل منصة بدقة
    "youtube":  0xFF0000,            # أحمر
    "kick":     0x53FC18,            # أخضر
    "tiktok":   0x111111,            # أسود
    "facebook": 0x1877F2,            # أزرق
    "twitch":   0x9146FF,            # بنفسجي
}
# قوالب آمنة ومحددة يختار منها صانع المحتوى شكل بطاقة تنبيه البث.
STREAMER_THEMES = {
    "platform": {"label": "🌐 ألوان المنصة", "color": None},
    "ember": {"label": "🔥 وهج ناري", "color": 0xFF7A24},
    "ocean": {"label": "🌊 أزرق محيطي", "color": 0x3498DB},
    "royal": {"label": "👑 بنفسجي ملكي", "color": 0x9B59B6},
    "emerald": {"label": "💎 زمردي", "color": 0x2ECC71},
}
PLATFORM_CHANNELS = {                # توافق قديم فقط؛ لم تعد وجهة نشر
    "youtube":  CH_STREAM_YOUTUBE,
    "kick":     CH_STREAM_KICK,
    "tiktok":   CH_STREAM_TIKTOK,
    "facebook": CH_STREAM_FACEBOOK,
    "twitch":   CH_STREAM_TWITCH,
}
# ألوان سريعة جاهزة لاستخدامها في لوحة إدارة الرومات وتنسيق المحتوى
PRESET_COLORS = {
    "red":    ("🔴 أحمر",      0xFF0000),
    "green":  ("🟢 أخضر",    0x53FC18),
    "black":  ("⚫ أسود",    0x111111),
    "blue":   ("🔵 أزرق",     0x1877F2),
    "purple": ("🟣 بنفسجي", 0x9146FF),
    "gold":   ("🟡 ذهبي",     0xF1C40F),
}
STREAM_FAIL_LIMIT = 5                # محاولات فاشلة → تهدى10 دقايق
STREAM_FAIL_COOLDOWN = 600
MAX_SERVICES_PER_SELLER = 3          # حد المتجر في المودال
SHOP_MIN_LEVEL = 5                   # حماية المتجر المزدوجة: أقل مستوى لعرض خدمة في السوق
SHOP_MAX_OPEN_DEALS = 2              # أقصى تذاكر صفقات مفتوحة للمشتري في نفس الوقت

VOICE_XP_INTERVAL = 60       # كل دقيقة تُحتسب نقاط الفويس
CHAT_XP_COOLDOWN = 60
XP_MIN, XP_MAX = 4, 9

# ══════════════════════ فلتر الشتائم المتدرج ══════════════════════
# مسح فوري + تحذير مسجّل + طرد من الفويس + كتم متصاعد (دقايق → ساعة → أيام)
# + سحب رتبة Verified مع التكرار
PROFANITY_TIMEOUT_MIN = 2            # مدة أول مخالفة (دقيقتين)
PROFANITY_DECAY_DAYS = 7             # تصفير سجل المخالفات بعد 7 أيام التزام كامل
PROFANITY_STRIP_VERIFIED_STRIKE = 4  # سحب رتبة Verified بدايةً من المخالفة الرابعة
# (مدة الكتم بالدقايق، سحب Verified؟، وصف عربي، وصف إنجليزي)
PROFANITY_LADDER = [
    (2,     False, "دقيقتين",  "2 minutes"),   # مخالفة 1: دقايق
    (15,    False, "15 دقيقة", "15 minutes"),  # مخالفة 2: دقايق متصاعدة
    (60,    False, "ساعة",     "1 hour"),      # مخالفة 3: ساعة
    (1440,  True,  "يوم كامل", "1 day"),       # مخالفة 4: يوم + سحب Verified
    (4320,  True,  "3 أيام",   "3 days"),      # مخالفة 5: أيام + سحب Verified
    (10080, True,  "7 أيام",   "7 days"),      # مخالفة 6+: أسبوع + سحب Verified
]
# كلمات ≥4 حروف: تُبحث كجزء من الرسالة بعد توحيد الهمزات وحذف الفراغات
# تغطي كل اللهجات العربية (مصر + الخليج/السعودية + الشام + المغرب العربي + العراق + السودان)
PROFANITY_AR_SUB = [
    # مصري + فصحى + شامي + خليجي + عراقي + مغاربي + سوداني
    "كسامر", "كسمك", "كسمين", "كس امك", "كس اختك", "كس ابوك", "كسمكم",
    "نيكك", "نيك امك", "نيك اختك", "نيك موك", "نيكمك", "انيكك", "انيجك", "تنيك", "ينيك",
    "متناك", "متناكه", "متناكين", "منيوك", "منيوكه", "منايك", "منيكه",
    "قحبه", "قحاب", "قحبات", "كحبه", "كحاب", "كحبات",
    "شرموط", "شرموطه", "شراميط", "شرمايط",
    "معرص", "معرصه", "معرسه", "معرصين",
    "عاهره", "عاهرات", "داعره", "فاجره",
    "خولنه", "ياخول", "يا خول", "لبوه", "لبوات",
    "ديوث", "مخنث", "خنيث", "خانثي", "خنثي", "لوطي",
    "طحان", "طحون", "ميبون", "مابون", "عطاي", "ترمتك", "نحويك", "حويك",
    "ابن القحبه", "ابن الكحبه", "ابن الشرموطه", "ابن المتناكه", "ابن الكلب", "ابن الوسخه", "ابن الحرام", "ابن الزنا", "ابن العرص", "ابن المره",
    "خنزير", "خنازير", "زبيله", "يا حيوان", "يا سافل", "يا حقير",
    "يلعنك", "يلعن شرفك", "يلعن دينك", "يلعن ابوك", "يلعن امك", "يلعن والديك", "ينعن دينك", "ينعن ابوك", "يلعن",
    "يخرب بيت", "يخرب بيتكم", "تفهك", "امص زبي", "مص زبي", "كل زق", "اكل زق", "كل خرا", "اكل خرا",
    "يبنط", "يبهن",
]
# كلمات قصيرة: تُقارن ككلمة كاملة بس (عشان مفيش أخطاء زي "أكس بوكس" أو "حساب")
PROFANITY_AR_WORD = [
    "خرا", "خراا", "خرااا", "خره", "خرة", "خراء", "زق", "زقق",
    "طيز", "طيزك", "طيزه", "ترمه", "نني",
    "عاهرة", "قحبة", "كحبة", "لبوة", "شرموط", "خول", "عرص", "ديوث",
    "كس", "كسك", "كسم", "كسه", "زب", "زبك", "زبي", "زبه", "عير", "عيري", "اير", "ايري",
    "نيك", "نيج", "منيك", "ناك", "طز", "تف", "تفو", "وسخ", "سافل", "حقير",
    "كلب", "حمار", "اكسك", "فوك", "كواد", "قواد", "زامل", "عطاي", "ميبون",
]
# شتائم عالمية بالحروف اللاتينية (إنجليزي + فرانكو آراب + فرنسي + إسباني + ألماني + تركي + روسي + إيطالي + برتغالي)
PROFANITY_EN = [
    # English
    "fvck", "fuck", "fucking", "fucked", "fucker", "fuk", "fck", "motherfucker", "mofo",
    "shit", "shitty", "shithead", "bullshit", "dipshit", "horseshit",
    "bitch", "bitches", "bitching", "bastard", "cunt", "pussy", "dick", "dickhead", "cock", "cocksucker",
    "whore", "slut", "sluts", "slutty", "ass", "asshole", "arse", "arsehole", "dumbass", "jackass",
    "nigger", "nigga", "faggot", "fag", "retard", "retarded",
    "wanker", "bollocks", "twat", "scumbag", "prick", "knobhead", "stfu", "kys",
    "blowjob", "handjob", "cumshot", "porn", "pornhub", "hentai",
    # Franco-Arab (مصري/خليجي/شامي/مغاربي بالحروف اللاتينية)
    "ksmk", "ksemk", "kosom", "kosomak", "kosomk", "kosomkom", "kosomek",
    "sharmota", "sharmouta", "sharmoota", "metnak", "mitnak", "manyak", "manyok", "manyouk",
    "khawal", "5awal", "labwa", "ma3ras", "m3rs", "3ars", "ars",
    "zebi", "zbi", "zebak", "teez", "tizak", "tizek",
    "kahba", "qahba", "9ahba", "zamel", "3atay", "atay", "nikmok", "nikomek", "nayek", "ta7an",
    "5ara", "khara", "7mar", "7omar", "ibnkalb", "fok",
    # French (فرنسي)
    "putain", "merde", "salope", "connard", "connasse", "encule", "enculer", "batard",
    "pute", "bordel", "nique", "ntm", "fdp", "filsdepute", "couille", "tapette",
    # Spanish (إسباني)
    "puta", "puto", "putamadre", "cabron", "pendejo", "pendeja", "gilipollas", "maricon",
    "mierda", "chinga", "chingar", "chingada", "verga", "culero", "hijodeputa", "joder", "pelotudo", "boludo",
    # German (ألماني)
    "scheisse", "arschloch", "hurensohn", "fotze", "wichser", "schlampe", "missgeburt", "vollidiot", "verpiss",
    # Turkish (تركي)
    "amk", "orospu", "siktir", "sikim", "sikeyim", "gotveren", "yarrak", "pezevenk", "kahpe", "ananisikeyim",
    # Russian Latin (روسي لاتيني)
    "blyat", "blyad", "suka", "cyka", "pizdec", "pizda", "nahui", "nahuy", "ebat", "yebat", "mudak", "pidor", "pidoras",
    # Italian & Portuguese (إيطالي وبرتغالي)
    "vaffanculo", "stronzo", "troia", "cazzo", "minchia", "coglione",
    "porra", "caralho", "buceta", "filhodaputa", "viado", "arrombado",
]
# شتائم بالكتابة السيريلية (روسي/أوكراني)
PROFANITY_CYRILLIC = [
    "блять", "блядь", "сука", "пиздец", "пизда", "нахуй", "хуй", "ебать", "ебан", "пидор", "мудак", "шлюха", "гандон",
]

# ══════════════════════ روابط احتيال/دعوات ══════════════════════
SCAM_PATTERNS = [
    r"free.?nitro", r"\bnitro.?free\b", r"discord.?nitro.?free",
    r"discord.?gift", r"nitro.?drop", r"gift.?discord",
    r"steamcommunity\.com/gift", r"steam.?gift", r"claim.?your.?nitro",
    r"gift.?card.?free", r"niter.?discord", r"discorcl", r"dlscord",
    r"grabify\.link", r"iplogger\.(?:org|com|co|ru)", r"2no\.co",
    r"yip\.su", r"blasze\.tk", r"ps3cfw\.com",
]
INVITE_PATTERNS = [
    r"discord(?:app)?\.com/invite/", r"discord\.gg/",
    r"dsc\.gg/", r"invite\.gg/", r"discord\.me/",
]
# السلو مود التلقائي — الرومات اللي بيتراقب ضغطها (اسم الروم = نفس المفتاح)
AUTO_SLOW_NAMES = [CH_CHAT, GAM_CHAT, GCH_CHAT]
AUTO_SLOW_RULES = [(40, 5), (20, 3)]   # (رسائل/دقيقة → ثواني slowmode) — تنازلي
AUTO_SLOW_INTERVAL = 60

MEDIA_ONLY_CHANNELS = [CH_MEDIA, GCH_CLIPS]
SUGGESTIONS_CHANNEL = CH_SUGGESTIONS

# ── [إصلاح M-3] كولداون لكل مستخدم ضد فيضان بطاقات المواعيد والاقتراحات ──
WHEN_COOLDOWN = 600        # ثوانٍ بين كل ميعاد `/when` وآخر لنفس العضو (10 دقائق)
SUGGEST_COOLDOWN = 900     # ثوانٍ بين كل اقتراح وآخر لنفس العضو (15 دقيقة)
SALUTE_WEEKLY_LIMIT = 3    # [إصلاح M-4] الحد الأسبوعي للتزكيات (ذرية الفحص والإدراج)
SALUTE_MONTH_SAME_DAYS = 30  # منع تزكية نفس الشخصين خلال 30 يومًا

# ── [إصلاح F-17/16] القائمة البيضاء للرسائل الدائمة ──
# البطاقات الوظيفية التفاعلية الـ 14 المستثناة صراحةً من سياسة delete_after:
# كل واحدة منها تربط أزرار persistent views لازم تفضل شغالة بعد أي restart،
# وحذفها تلقائيًا يكسر الوظيفة (تصويت/حضور/تحكم روم/تفعيل). كل ما عداها
# رسالة مؤقتة بقيمة delete_after من الثوابت أعلاه.
PERSISTENT_CARD_WHITELIST = (
    "welcome_greet_card",   # 1) بطاقة التحية العمومية + زر الترحيب (+10XP يومي)
    "gate_panel",           # 2) بوابة التفعيل (Captcha + أزرار التوثيق)
    "rules_panel",          # 3) القوانين (زر «فهمت القوانين»)
    "tickets_panel",        # 4) لوحة التذاكر + كارت التذكرة (إغلاق/تقييم)
    "shop_panel",           # 5) لوحة المتجر + كارت الخدمة/الصفقة (أقسام المتجر)
    "invites_hub_panel",    # 6) مركز الدعوات
    "game_hub_panel",       # 7) لوحة الروومات (الألعاب)
    "smart_hub_panel",      # 8) لوحة الروومات الترفيهية
    "admin_rooms_panel",    # 9) لوحة إدارة الروومات (الإشراف)
    "roles_panels",         # 10) لوحات الرتب الثلاث (الدول/الرتب/التنبيهات)
    "guide_panels",         # 11) الأدلة الثابتة (أوامر/ترقيات/إدارة) + شريط كل روم sticky
    "suggestion_card",      # 12) بطاقة الاقتراح (تصويت + ثريد نقاش)
    "session_card",         # 13) بطاقة الميعاد (حضور/جاي + تذكير)
    "social_game_cards",    # 14) تحدي السكواد wildcard + جولة التجسس + بطاقة GG/التزكية
)

# ══════════════════════ نصوص اللوحات الثابتة — عربي فقط (الردود الخاصة تظل ثنائية حيث تلزم) ══════════════════════
DM_TRAP_TEXT = (
    "🚨 **تنبيه أمني**\n\n"
    "كتبتَ في قناة المصيدة الأمنية. قد يعني ذلك أن حسابك تعرّض للاختراق.\n"
    "اتخذ هذه الخطوات الآن:\n"
    "1. غيّر كلمة مرور Discord، ثم سجّل الخروج من كل الأجهزة.\n"
    "2. فعّل المصادقة الثنائية من إعدادات الحساب.\n"
    "3. لا تمسح رموز QR ولا تفتح روابط مجهولة.\n"
    "4. إذا كنت دخلت القناة بالخطأ، غادرها واستخدم قناة الشات العام.\n\n"
    "طُبّق كتم تلقائي لمدة 7 أيام."
)

VERIFY_SUCCESS = (
    "✅ تم التحقق بنجاح\n"
    "أهلًا بك في بيت الإخوة!\n"
    "• أُضيفت رتبة البداية تلقائيًا.\n"
    "• اختر دولتك وتنبيهاتك من قناة الرتب.\n"
    "• ابدأ التعارف في الشات العام."
)


def trap_warning_embed():
    """تحذير المصيدة الأمنية بنص عربي موجز مضبوط الاتجاه."""
    import discord
    e = discord.Embed(
        title="🚨 تنبيه أمني: ممنوع الكتابة في هذه القناة",
        description=(
            f"{panel_rule()}\n"
            f"{panel_badge('off', 'قناة أمنية — الكتابة فيها تُكشف تلقائيًا')}\n\n"
            f"{panel_section('ليه القناة دي موجودة؟')}\n"
            "دي فخ أمني لاكتشاف الحسابات المخترقة؛ أي عضو يكتب فيها يُكشف فورًا.\n\n"
            f"{panel_section('اللي حاصل مع أي رسالة')}\n"
            + panel_bullets([
                f"رسائل غير الإداريين تُحذف فورًا، ويُطبّق كتم لمدة {TRAP_TIMEOUT_DAYS} أيام.",
                "فتحتها بالخطأ؟ غادرها واستخدم قناة الشات العام.",
            ])
        ),
        color=PANEL_COLORS["danger"])
    e.set_footer(text=panel_footer("هذه القناة مخصّصة للتنبيه الأمني."))
    return e

NATION_TIP_AR = "💬 تقدر تلاقي الجميع في قناة الشات العام."
NATION_TIP_EN = NATION_TIP_AR  # توافق مع النداء القديم — النص أصبح عربيًا واحدًا


def gate_embed():
    import discord
    e = discord.Embed(
        title="🚪 تفعيل العضوية",
        description=(
            f"{panel_rule()}\n"
            "بوابة الدخول الوحيدة لقنوات البيت — تحقّق مرة واحدة ومباشرة تبدأ رحلتك.\n\n"
            f"{panel_section('خطوات التفعيل')}\n"
            + panel_steps([
                "اضغط زر **تفعيل عضويتي** بالأسفل.",
                "أدخل الكود المكوّن من 5 حروف وأرقام الظاهر في الصورة.",
                "قنوات السيرفر تُفتح لك بعد نجاح التحقق.",
            ])
        ),
        color=PANEL_COLORS["success"])
    e.set_footer(text=panel_footer(
        "تنبيه: الروابط الاحتيالية ودعوات السيرفرات الأخرى تُحذف تلقائيًا."))
    return e


def rules_embed():
    """لوحة القوانين: فقرات قصيرة عربية فقط، ومن دون أسهم ملتبسة في RTL."""
    import discord
    e = discord.Embed(
        title="📜 قوانين السيرفر",
        color=PANEL_COLORS["warning"])
    e.description = (
        f"{panel_rule()}\n"
        "**أهلًا بك في بيت الإخوة**\n"
        "اقرأ القوانين قبل المشاركة — سطر واحد من الاحترام يغني عن مئة تنبيه.\n\n"
        f"{panel_section('عقودك عند المخالفة')}\n"
        + panel_bullets([
            "التنبيه أولًا، ثم الكتم المتصاعد، وقد يصل إلى الحظر عند التكرار.",
            "الإداري يوثّق كل مخالفة في سجل الإدارة؛ القرار مبنى على دليل.",
            "لا تعترض على عقوبة في الشات العام — استخدم تذكرة استئناف من القانون 7.",
        ])
    )
    e.add_field(
        name="1️⃣ الاحترام المتبادل",
        value=(
            "• يُمنع السبّ أو التنمّر أو الإساءة بسبب الدين أو الجنسية أو الشكل أو الصوت أو اللون.\n"
            "• الاختلاف مسموح؛ الإهانة غير مقبولة.\n"
            "• تتدرج العقوبة حسب الحالة من تنبيه إلى كتم، وقد تصل إلى الحظر."
        ),
        inline=False)
    e.add_field(
        name="2️⃣ الألفاظ واحترام الآخرين",
        value=(
            "• يحذف الفلتر الألفاظ المسيئة تلقائيًا. وقد يتبع ذلك تحذير أو إخراج من القناة الصوتية وكتم متصاعد.\n"
            f"• عند تكرار المخالفة، قد تُسحب رتبة التفعيل ابتداءً من المخالفة رقم {PROFANITY_STRIP_VERIFIED_STRIKE}."
        ),
        inline=False)
    e.add_field(
        name="3️⃣ منع السبام والإعلانات",
        value=(
            "• يُمنع تكرار الرسائل أو نشر الإعلانات والدعوات دون إذن الإدارة.\n"
            "• تُحذف الروابط الاحتيالية ودعوات السيرفرات الأخرى، وقد تؤدي إلى الحظر.\n"
            "• قنوات الصور واللقطات مخصّصة للصور والفيديو فقط."
        ),
        inline=False)
    e.add_field(
        name="4️⃣ البيع والشراء الآمن",
        value=(
            f"• نشر الخدمات متاح للأعضاء من المستوى {SHOP_MIN_LEVEL} فأعلى، وبحد أقصى {MAX_SERVICES_PER_SELLER} خدمات لكل بائع.\n"
            "• استخدم تذكرة الصفقة لإتمام البيع أو الشراء بإشراف الإدارة.\n"
            "• الاحتيال يؤدي إلى حظر دائم. إساءة استخدام التذاكر قد تؤدي إلى كتم مؤقت."
        ),
        inline=False)
    e.add_field(
        name="5️⃣ قنوات الألعاب والصوت",
        value=(
            "• استخدم قنوات الألعاب لإنشاء روم صوتي أو للانضمام إلى روم مناسب.\n"
            "• يُمنع إزعاج الأعضاء أو تعطيل الرومات الصوتية.\n"
            "• قدّم أفكارك في قناة الاقتراحات؛ ستظهر للأعضاء للتصويت عليها."
        ),
        inline=False)
    e.add_field(
        name="6️⃣ الرتب والتدرّج",
        value=(
            "• تحصل على رتبة البداية بعد إتمام التحقق.\n"
            "• الترقيات التلقائية: متفاعل عند المستوى 5، محترف عند 10، أخ عند 18، وأسطورة عند 30.\n"
            "• التقديم على رتب صانع المحتوى والرتب الخاصة يكون عبر التذاكر، بعد مراجعة الإدارة.\n"
            "• رتب الإدارة يمنحها المؤسس حسب المسؤولية، ولا تُمنح بطلب مباشر."
        ),
        inline=False)
    e.add_field(
        name="7️⃣ الاستئناف والتواصل مع الإدارة",
        value=(
            "• إذا كنت تعترض على عقوبة، افتح تذكرة استئناف من قناة الدعم والتذاكر.\n"
            "• تُراجع الإدارة الاعتراض، ثم يكون قرارها نهائيًا. التزم بالاحترام أثناء الحوار."
        ),
        inline=False)
    e.set_footer(text=panel_footer("شكرًا لمساعدتنا في الحفاظ على مجتمع آمن."))
    return e

def welcome_text(member_mention):
    return (
        f"🎉 أهلًا {member_mention} في بيت الإخوة!\n"
        "ابدأ من قناة التفعيل، ثم اختر دولتك من قناة الرتب."
    )

def verify_success_embed():
    import discord
    embed = discord.Embed(
        title="✅ تم التحقق بنجاح",
        description=VERIFY_SUCCESS,
        color=0x2ECC71)
    return bidi_fix_embed(embed)

def lockdown_alert(title, desc, color=0xE74C3C):
    import discord
    e = discord.Embed(title=title, description=desc, color=color,
                      timestamp=discord.utils.utcnow())
    e.set_footer(text="وضع الطوارئ يتفك تلقائيًا بعد 15 دقيقة هدوء تام")
    return e

# ══════════════════════ تنسيق ديسكورد الاحترافي (Bold + Proper Title Case + Headers + Subtext) ══════════════════════
_BOLD_SANS_MAP = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789",
    "𝗔𝗕𝗖𝗗𝗘𝗙𝗚𝗛𝗜𝗝𝗞𝗟𝗠𝗡𝗢𝗣𝗤𝗥𝗦𝗧𝗨𝗩𝗪𝗫𝗬𝗭𝗮𝗯𝗰𝗱𝗲𝗳𝗴𝗵𝗶𝗷𝗸𝗹𝗺𝗻𝗼𝗽𝗾𝗿𝘀𝘁𝘂𝘃𝘄𝘅𝘆𝘇𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵"
)

# أسماء العلامات والمصطلحات الإنجليزية بكتابتها الواقعية الدقيقة
_PROPER_BRAND_CASE = {
    "youtube": "YouTube", "tiktok": "TikTok", "facebook": "Facebook",
    "kick": "Kick", "twitch": "Twitch", "discord": "Discord",
    "pubg": "PUBG", "gta": "GTA", "cs2": "CS2", "ea": "EA", "fc": "FC",
    "fifa": "FIFA", "afk": "AFK", "vip": "VIP", "xp": "XP", "2fa": "2FA",
    "captcha": "CAPTCHA", "pc": "PC", "ps5": "PS5", "ps4": "PS4",
    "xbox": "Xbox", "ios": "iOS", "valorant": "Valorant",
    "fortnite": "Fortnite", "minecraft": "Minecraft", "roblox": "Roblox",
    "lol": "LoL", "cod": "COD", "fps": "FPS", "pvp": "PvP", "rp": "RP",
}


def to_bold_unicode(text: str) -> str:
    """تحويل الأحرف اللاتينية والأرقام لخط مضلّع سميك أنيق (Bold Sans Unicode)."""
    return (text or "").translate(_BOLD_SANS_MAP)


def normalize_discord_name(text: str) -> str:
    """تطبيع أسماء القنوات/الأقسام/الرتب (Bold Unicode ↔ ASCII عادي) للمطابقة الذكية بدون تكرار عند الترقية."""
    import re
    import unicodedata
    s = _BIDI_CLEAN_RX.sub("", unicodedata.normalize("NFKD", text or ""))
    s = s.replace("\ufe0f", "").replace("｜", "|").replace("┇", "|").replace("・", "-")
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


# تسميات عربية مبسّطة لأشهر أخطاء التشغيل في النصوص الظاهرة للأعضاء/الإدارة.
# الاسم التقني الكامل يبقى في السجلات (log.exception) ولا يُعرض للمستخدم.
_ERROR_LABELS_AR = {
    "Forbidden": "صلاحيات ناقصة",
    "PermissionError": "صلاحيات ناقصة",
    "NotFound": "العنصر غير موجود",
    "HTTPException": "خطأ من ديسكورد",
    "RateLimited": "ضغط طلبات مؤقت",
    "TimeoutError": "انتهت المهلة",
    "ConnectionError": "مشكلة اتصال",
    "FileNotFoundError": "ملف ناقص",
}


def error_label(exc_or_type) -> str:
    """يرجع وصفًا عربيًا مبسّطًا لأشهر الأخطاء، أو اسم النوع التقني لو غير معروف."""
    name = exc_or_type.__name__ if isinstance(exc_or_type, type) else type(exc_or_type).__name__
    return _ERROR_LABELS_AR.get(name, name)


def proper_english_case(text: str) -> str:
    """ضبط كل كلمة إنجليزية بأول حرف كبير زي ما بتتكتب في الواقع (YouTube / TikTok / General Chat...)."""
    import re
    if not text:
        return ""
    def _fix_word(m):
        w = m.group(0)
        low = w.lower()
        if low in _PROPER_BRAND_CASE:
            return _PROPER_BRAND_CASE[low]
        # لو الكلمة كلها صغيرة أو مختلطة عادي → نكبر أول حرف
        if w.islower():
            return w[0].upper() + w[1:]
        return w
    return re.sub(r"[A-Za-z][A-Za-z0-9']*", _fix_word, text)


def beautify_en(text: str) -> str:
    """تجميل أي نص إنجليزي: ضبط أول حرف كبير صح + تحويله لخط مضلّع سميك أنيق."""
    return to_bold_unicode(proper_english_case(text))


def beautify_channel_name(raw_name: str, is_voice: bool = False) -> str:
    """تجميل اسم أي قناة جديدة: حروف إنجليزية بأول حرف كبير مضلّعة تحافظ على جمالها داخل ديسكورد."""
    s = (raw_name or "").strip()
    if not s:
        return s
    styled = beautify_en(s)
    if not is_voice:
        styled = styled.replace(" ", "-")
    return styled[:95]


def format_discord_showcase(title: str, body: str, color: int = 0x5865F2,
                            subtitle: str = "", footer: str = ""):
    """منسّق ديسكورد الإبداعي: عناوين ### + Bold + Blockquote > + Subtext -# + فواصل أنيقة."""
    import discord
    lines = []
    if subtitle:
        lines.append(f"> **{proper_english_case(subtitle)}**")
        lines.append("╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈")
    raw_lines = [ln.rstrip() for ln in (body or "").splitlines()]
    formatted = []
    for ln in raw_lines:
        s = proper_english_case(ln.strip())
        if not s:
            formatted.append("")
        elif s.startswith(("#", ">", "-", "*", "•", "▪", "◈", "✦")):
            formatted.append(s)
        else:
            formatted.append(f"◈ **{s}**" if len(s) <= 75 else f"> {s}")
    if formatted:
        lines.append("\n".join(formatted))
    lines.append(f"\n-# ✦ {SERVER_NAME} • Smart Discord Showcase")
    desc = "\n".join(lines)[:4000]
    e = discord.Embed(
        title=f"✦ {beautify_en(title)}"[:256],
        description=desc,
        color=color,
        timestamp=discord.utils.utcnow())
    e.set_footer(text=append_creator_signature(proper_english_case(footer)))
    return e


# ══════════════════════ مساعدات نصوص الأوامر الذكية حسب الرتبة ══════════════════════
# المفتاح: 1 = عضو موثّق/للجميع | "streamer" = صانع محتوى | 2 = دعم فني | 3 = مشرف | 4 = رئيس إدارة/نائب | 5 = مؤسس
HELP_SECTIONS = [
    (1, "✅ أوامر العضو", [
        ("/profile", "📈 بطاقتك ومستواك ومقتنياتك — بياناتك تظهر لك أنت فقط"),
        ("/leaderboard • /invites", "🏆 ترتيبك الخاص + رابط وإحصاءات دعوتك الخاصة"),
        ("/daily • /quests", "🎁 مكافأتك اليومية ومهامك — تظهر لك برد خاص"),
        ("/squad", "🧬 سجل لعبك الصوتي أنت فقط"),
        ("/salute", "🫡 أرسل تزكية شرف عامة لزميل لعبت معه 15+ دقيقة"),
        ("/when • /whenis", "🕘 موعد عام بأعداد حضور فقط (الأسماء مخفية) + تحويل وقتك الخاص"),
        ("/cosmetics • /gift", "🛡️ إدارة زينتك الخاصة أو إهداء نقاط برسالة خاصة"),
        ("/gameroom", "🎮 تحكم في رومك الصوتي الذكي"),
        ("/creators", "📺 قائمة قنوات كل صانع حسب المنصات المرتبطة"),
        ("/about", "ℹ️ معلومات عن Sam Official وميزات البوت"),
        ("/help", "🧭 دليل الأوامر المتاحة لرتبتك الحالية"),
        ("كليك يمين على أي رسالة", "🔖 احفظ الرسالة في الخاص • 🚨 أرسل بلاغًا سريًا للإدارة"),
    ]),
    ("streamer", "🎥 أدوات صانع المحتوى", [
        ("/creator", "🎛️ لوحة خاصة لربط حساباتك، معاينة التنبيهات، اختيار القالب وإعلان البث"),
        ("/creators", "📺 عرض قنوات البث والفيديو لكل صانع ومنصة مرتبطة"),
        ("YouTube • Twitch • Kick • TikTok • Facebook", "📡 تُنشأ القنوات عند ربط الحساب فقط؛ فيديوهات YouTube لها قناة مستقلة"),
    ]),
    (2, "🎧 أوامر الدعم الفني", [
        ("/warn • /warnings", "⚠️ إدارة الإنذارات وسجل المخالفات — الردود خاصة"),
        ("/mute • /unmute", "🔇 كتم مؤقت وفك الكتم عن الأعضاء الأقل رتبة"),
        ("/lock • /unlock • /slowmode", "🔒 قفل وفتح القنوات وتحديد الوضع البطيء"),
    ]),
    (3, "⚔️ أوامر المشرف", [
        ("/clear • /clearwarn • /kick", "🧹 مسح الرسائل وإدارة الإنذارات أو طرد عضو — النتائج خاصة"),
        ("/giverank • /takerank", "🎭 منح أو سحب الرتب المصرّح بها"),
        ("/managerooms", "🛠️ إدارة القنوات والأقسام دون إنشاء نسخ مكررة"),
        ("/streamer-admin add|remove", "📺 إدارة أقسام صنّاع المحتوى المعتمدين"),
    ]),
    (4, "🛡️ أوامر رئيس الإدارة والنائب", [
        ("/announce • /mvp", "📢 نشر إعلان رسمي + معاينة أو نشر بطاقة نجم الأسبوع والشهر بهدوء"),
        ("/testwelcome • /health", "🎉 معاينة بطاقة الترحيب بكل ثيماتها + لوحة صحة البوت والاستضافة (ذاكرة/مهام)"),
        ("/ban • /raidmode", "🔨 حظر نهائي + تفعيل/فك وضع الطوارئ الشامل يدويًا"),
        ("/update • /fixperms", "🔎 ابدأ بمعاينة التحديث؛ الإصلاح قد يغيّر الموارد والصلاحيات"),
    ]),
    (5, "👑 أوامر المؤسس", [
        ("/setup", "🏗️ بناء وتهيئة السيرفر بالكامل من الصفر"),
        ("/update", "🔎 معاينة/تطبيق تحديثات البوت الآمنة"),
        ("/wipe", "🧨 مسح شامل لإعادة التأسيس (خطر — للمالك فقط)"),
    ]),
]
