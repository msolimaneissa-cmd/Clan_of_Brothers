# -*- coding: utf-8 -*-
# ════════════════════════════════════════════════════════════════
#   config.py — كل الإعدادات والنصوص (عدّل أي نص من هنا من غير
#   ما تلمس منطق البوت في bot.py إطلاقًا)
#   السياسة: العناوين AR│EN • مصطلحات الجيمرز إنجليزي • الباقي
#   ثنائي اللغة عشان الأجنبي والعربي يفهموا كل حاجة
# ════════════════════════════════════════════════════════════════

import os
from datetime import datetime, timedelta, timezone
try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None

# ── اسم السيرفر الرسمي ──
# النسخة المزخرفة للرسايل والإيمبدات + نسخة عادية للكارت المصوّر والكونسول
SERVER_NAME = "𝐂𝐥𝐚𝐧 𝐨𝐟 𝐁𝐫𝐨𝐭𝐡𝐞𝐫𝐬"
SERVER_NAME_PLAIN = "Clan of Brothers"

def _load_dotenv(path: str = None):
    """يحمّل ملف .env إلى متغيرات البيئة (بدون مكتبات إضافية).
    المتغيرات المعرّفة في النظام ليها الأولوية."""
    if path is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        if not os.path.isfile(path):
            return
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key, val = key.strip(), val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except Exception:
        pass


_load_dotenv()

# ── التوكن والمعرّفات ──────────────────────────────────────────
TOKEN = os.environ.get("DISCORD_TOKEN", "")          # التوكن في .env (DISCORD_TOKEN=...) — مش في الكود أبدًا
GUILD_ID = int(os.environ.get("GUILD_ID", "0") or 0)  # (اختياري) ID السيرفر = أوامر سلاش فورية
DB_FILE = os.environ.get("DB_FILE", "clan_brothers.db")
ASSETS_DIR = "assets"                                # ملفات GIF المحلية: warning/verify/rules/welcome/roles/shop/tickets
BACKUP_DIR = "backups"                               # نسخ احتياطية تلقائية يومية
BACKUP_KEEP = 7                                      # الاحتفاظ بآخر 7 نسخ

# ── التوقيت: توقيت مصر (Africa/Cairo) + توقيت ديسكورد الديناميكي لكل عضو ببلده ──
TIMEZONE = os.environ.get("BOT_TIMEZONE", "Africa/Cairo")


def _resolve_tz(name: str):
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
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

# ══════════════════════ الرتب ══════════════════════
# ── الأسماء: emoji + عربي │ إنجليزي — كل رتبة بتحكي عن أصحابها ──
FOUNDER_ROLE = "👑・المؤسس｜Founder"
CO_FOUNDER_ROLE = "⚜️・شريك التأسيس｜Co-Founder"
HEAD_ADMIN_ROLE = "🛡️・رئيس الإدارة｜Head Admin"
MODERATOR_ROLE = "⚖️・المشرف｜Moderator"
SUPPORT_ROLE = "🎧・الدعم｜Support"

CLAN_ROLE = "⚔️・محارب الكلان｜𝗖𝗹𝗮𝗻 𝗪𝗮𝗿𝗿𝗶𝗼𝗿"
VIP_ROLE = "💎・نخبة السيرفر｜𝗘𝗹𝗶𝘁𝗲"
STREAMER_ROLE = "📺・ستريمر｜𝗦𝘁𝗿𝗲𝗮𝗺𝗲𝗿"
PRINCESS_ROLE = "🌸・بنات｜𝗚𝗶𝗿𝗹𝘀"
GAMER_ROLE = "🎮・جيمر｜𝗚𝗮𝗺𝗲𝗿"

LEGEND_ROLE = "🌟・الأسطورة｜𝗟𝗲𝗴𝗲𝗻𝗱"      # Level 30+ — القمة
BROTHER_ROLE = "🧡・الإخوة｜𝗕𝗿𝗼𝘁𝗵𝗲𝗿𝘀"      # Level 15+ — قلب الكلان
ACTIVE_ROLE = "⭐・المتميزون｜𝗔𝗰𝘁𝗶𝘃𝗲"      # Level 5+ — أوائل الخطوة
VERIFIED_ROLE = "✅・موثّق｜𝗩𝗲𝗿𝗶𝗳𝗶𝗲𝗱"
ENGLISH_ROLE = "🌐・إنجليزي｜𝗘𝗻𝗴𝗹𝗶𝘀𝗵"
INTERNATIONAL_ROLE = "🌍・عالمي｜𝗜𝗻𝘁𝗲𝗿𝗻𝗮𝘁𝗶𝗼𝗻𝗮𝗹"

NEWS_ROLE = "📢・الأخبار｜𝗔𝗻𝗻𝗼𝘂𝗻𝗰𝗲𝗺𝗲𝗻𝘁𝘀"
TOURNAMENT_ROLE = "🏆・البطولات｜𝗧𝗼𝘂𝗿𝗻𝗮𝗺𝗲𝗻𝘁𝘀"
PING_ROLE = "🔔・تنبيهات｜𝗔𝗹𝗲𝗿𝘁𝘀"

# مستوى الصلاحية: 5 مؤسس/مالك — 4 رئيس أدمن — 3 مشرف — 2 دعم — 1 عضو
STAFF_LEVELS = {
    FOUNDER_ROLE: 5,
    CO_FOUNDER_ROLE: 4,   # بدون /wipe — نزعنا الـ admin وبنزّل مستوى الأوامر كمان
    HEAD_ADMIN_ROLE: 4,
    MODERATOR_ROLE: 3,
    SUPPORT_ROLE: 2,
}

# الهرم كما يُرتَّب تلقائيًا تحت رتبة البوت (من فوق لتحت)
ROLE_HIERARCHY = [
    # الإدارة (يدوية فقط من المؤسس/الإدارة)
    FOUNDER_ROLE, CO_FOUNDER_ROLE, HEAD_ADMIN_ROLE, MODERATOR_ROLE, SUPPORT_ROLE,
    # الكلان والرتب الخاصة (تُمنح يدويًا فقط بعد المراجعة — لا تُختار من لوحة الرتب)
    CLAN_ROLE, VIP_ROLE, STREAMER_ROLE, PRINCESS_ROLE,
    # التفاعل ونوع العضو
    GAMER_ROLE, LEGEND_ROLE, BROTHER_ROLE, ACTIVE_ROLE, VERIFIED_ROLE,
    # التنبيهات
    NEWS_ROLE, TOURNAMENT_ROLE, PING_ROLE,
]

# رتب التنبيهات — لازم تكون mentionable عشان /announce والبطولات
# تبعت تنبيه حقيقي للمشتركين (من غيرها المنشن بيطلع نص ميت مش بيبلّغ حد)
MENTIONABLE_ROLES = [NEWS_ROLE, TOURNAMENT_ROLE, PING_ROLE]

# رتب الإدارة: (الاسم، اللون، hoist، صلاحيات مفتاحية)
# hoist = الرتبة تظهر في قسم منفصل فوق قايمة الأعضاء — الإدارة كلها ظاهرة للكل
# لا أحد تحت المؤسس له Administrator (حماية ضد اختراق الحساب)
STAFF_ROLE_DEFS = [
    (FOUNDER_ROLE, 0xF1C40F, True, ["administrator"]),
    # شريك التأسيس: صلاحيات إدارة عليا بدون administrator (حماية ضد اختراق الحساب)
    (CO_FOUNDER_ROLE, 0xE67E22, True, [
        "manage_guild", "manage_roles", "manage_channels", "manage_messages",
        "manage_nicknames", "kick_members", "ban_members", "moderate_members",
        "view_audit_log", "move_members", "mute_members"]),
    (HEAD_ADMIN_ROLE, 0xE74C3C, True, [
        "manage_guild", "manage_roles", "manage_channels", "manage_messages",
        "manage_nicknames", "kick_members", "ban_members", "moderate_members",
        "view_audit_log", "move_members", "mute_members"]),
    (MODERATOR_ROLE, 0x3498DB, True, [
        "manage_messages", "kick_members", "moderate_members",
        "view_audit_log", "manage_nicknames", "move_members", "mute_members"]),
    (SUPPORT_ROLE, 0x9B59B6, True, [
        "manage_messages", "moderate_members", "move_members", "mute_members"]),
]

SPECIAL_ROLE_DEFS = [
    (CLAN_ROLE, 0xC0392B, True),
    (VIP_ROLE, 0x00D1FF, True),
    (STREAMER_ROLE, 0x9146FF, True),
    (PRINCESS_ROLE, 0xFF69B4, True),
    (GAMER_ROLE, 0x5865F2, True),
    (LEGEND_ROLE, 0xFFD700, True),
    (BROTHER_ROLE, 0xE74C3C, True),
    (ACTIVE_ROLE, 0x2ECC71, True),
    (VERIFIED_ROLE, 0x2ECC71, False),
    (INTERNATIONAL_ROLE, None, False),
    (NEWS_ROLE, 0x1ABC9C, False),
    (TOURNAMENT_ROLE, 0xE67E22, False),
    (PING_ROLE, 0xF1C40F, False),
]

# رتب المستويات التلقائية: (الحد الأدنى للمستوى، الرتبة)
LEVEL_ROLE_RULES = [
    (5, ACTIVE_ROLE),
    (15, BROTHER_ROLE),
    (30, LEGEND_ROLE),
]

# ══════════════════════ الأمان 🔒 ══════════════════════
# صلاحيات @everyone الحد الأدنى — أي صلاحية خارج القائمة = ممنوعة
EVERYONE_SAFE_PERMS = [
    "view_channel", "read_message_history", "send_messages",
    "send_messages_in_threads",
    "embed_links", "add_reactions",
    "use_application_commands",
    "connect", "speak", "stream",
    "use_voice_activation", "send_polls",
]
# سلّم صلاحيات رتب المستويات — تراكمي: متميز ← إخوة ← أسطورة
# (attach_files و use_external_emojis و change_nickname و
#  create_public_threads اتشالت من @everyone واتنقلت هنا)
LEVEL_ROLE_PERMS = {
    ACTIVE_ROLE: ["change_nickname"],
    BROTHER_ROLE: ["attach_files", "use_external_emojis"],
    LEGEND_ROLE: ["create_public_threads"],
}
REQUIRE_2FA = True        # أي حد عنده صلاحيات إشراف لازم يفعّل التحقق بخطوتين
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

def nation_role_name(emoji, country):
    return f"{emoji} {country}"

ALL_NATION_NAMES = [nation_role_name(e, c) for e, c in ARAB_NATIONS + FOREIGN_NATIONS]

# ══════════════════════ الألعاب (10) — مصطلحات الجيمرز إنجليزي ══════════════════════
GAMES = [
    ("🎯", "VALORANT"),
    ("🪖", "PUBG MOBILE"),
    ("💣", "CALL OF DUTY"),
    ("🚗", "GTA V"),
    ("⚽", "EA SPORTS FC"),
    ("🛡️", "FORTNITE"),
    ("🔥", "FREE FIRE"),
    ("⛏️", "MINECRAFT"),
    ("🚀", "ROCKET LEAGUE"),
    ("🐉", "LEAGUE OF LEGENDS"),
]

def game_role_name(emoji, name):
    return f"{emoji} {name}"

GAME_ROLE_NAMES = [game_role_name(e, n) for e, n in GAMES]

# ══════════════════════ التصنيفات والرومات — عناوين مضلّعة 𝗔𝗥｜𝗘𝗡 ══════════════════════
# ترتيب السيرفر من فوق لتحت:
# البوابة ← الأخبار والإنجازات ← الساحة العامة ← الصوت والروومات
# ← ساحة الألعاب ← الكلان والبثوث ← السوق والدعم ← غرفة العمليات
CAT_GATEWAY = "🚪 ┇ البوابة ｜ 𝗚𝗔𝗧𝗘𝗪𝗔𝗬"
CAT_NEWS = "📣 ┇ الأخبار والإنجازات ｜ 𝗡𝗘𝗪𝗦"
CAT_GENERAL = "💬 ┇ الساحة العامة ｜ 𝗚𝗘𝗡𝗘𝗥𝗔𝗟"
CAT_VOICE = "🎙️ ┇ الصوت والروومات ｜ 𝗩𝗢𝗜𝗖𝗘 𝗭𝗢𝗡𝗘"
CAT_GAMING = "🎮 ┇ ساحة الألعاب ｜ 𝗚𝗔𝗠𝗜𝗡𝗚 𝗛𝗨𝗕"
CAT_CLAN = "⚔️ ┇ الكلان والبثوث ｜ 𝗖𝗟𝗔𝗡 & 𝗦𝗧𝗥𝗘𝗔𝗠𝗦"
CAT_SHOP = "🛒 ┇ السوق والدعم ｜ 𝗠𝗔𝗥𝗞𝗘𝗧 & 𝗦𝗨𝗣𝗣𝗢𝗥𝗧"
CAT_OPS = "🔐 ┇ غرفة العمليات ｜ 𝗦𝗧𝗔𝗙𝗙 𝗢𝗣𝗦"

MAIN_CATEGORIES = [CAT_GATEWAY, CAT_NEWS, CAT_GENERAL, CAT_VOICE,
                   CAT_GAMING, CAT_CLAN, CAT_SHOP, CAT_OPS]

# — البوابة (القوانين والترحيب ظاهرين للزائر قبل التفعيل — والمصيدة آخر روم
#   عشان مستخدمي الموبايل الجدد ما يقعوش فيها بالغلط) —
CH_RULES = "📜・rules-القوانين"
CH_VERIFY = "✅・verify-تفعيل-الحساب"
CH_WELCOME = "🎉・welcome-الترحيب"
CH_ROLES = "🎭・roles-الرتب"
CH_TRAP = "🚨・dont-type-لا-تكتب"        # مصيدة أمنية — آخر روم في البوابة
# — الأخبار والإنجازات —
CH_ANNOUNCE = "📢・announcements-الإعلانات"
CH_LEVELUP = "⭐・level-ups-الترقيات"     # روم ترقيات المستويات (اسم صغير عشان البحث يلاقيها)
# — الساحة العامة (شات واحد عام متكامل بدون شات إنجليزي منفصل) —
CH_CHAT = "💬・general-chat-الشات-العام"
CH_ENGLISH_CHAT = "💬・general-chat-الشات-العام"   # موحّد داخل الشات العام (بدون شات إنجليزي منفصل)
CH_INTRO = "👋・intro-عرف-نفسك"                    # كسر الجليد — أول تعريف = مكافأة XP
CH_MEDIA = "🖼️・media-صور-وفيديو"                  # قناة ثابتة للصور والفيديوهات
CH_SUGGESTIONS = "💡・suggestions-الاقتراحات"
# — الكلان والبثوث (5 قنوات بثوث ملوّنة حسب المنصة) —
CH_CLAN_CHAT = "⚔️・clan-chat-شات-الكلان"
CH_TOURNAMENTS = "🏆・tournaments-البطولات"
CH_STREAM_YOUTUBE  = "🔴・youtube-بثوث-يوتيوب"     # أحمر #FF0000
CH_STREAM_KICK     = "🟢・kick-بثوث-كيك"           # أخضر #53FC18
CH_STREAM_TIKTOK   = "⚫・tiktok-بثوث-تيكتوك"      # أسود #111111
CH_STREAM_FACEBOOK = "🔵・facebook-بثوث-فيسبوك"    # أزرق #1877F2
CH_STREAM_TWITCH   = "🟣・twitch-بثوث-تويتش"       # بنفسجي #9146FF
CH_SERVER_STREAMS  = CH_STREAM_YOUTUBE             # مرجع احتياطي للتوافق
STREAM_PLATFORM_CHANNELS = [
    CH_STREAM_YOUTUBE, CH_STREAM_KICK, CH_STREAM_TIKTOK,
    CH_STREAM_FACEBOOK, CH_STREAM_TWITCH,
]
# — الصوت —
CH_VOICE_MAIN = "🔊・voice-صوتي-عام"
CH_AFK = "🔇・afk-غائب-مؤقتا"
CH_TEMP_VOICE = "➕・temp-voice-اصنع-صوتك"
# — السوق والدعم —
CH_SHOP = "🛒・shop-السوق"
CH_TICKETS = "🎫・support-الدعم-والتذاكر"
# — العمليات —
CH_ADMIN = "🔐・staff-chat-شات-الإدارة"
CH_ADMIN_ROOMS = "🛠️・manage-rooms-إدارة-الرومات"  # لوحة الإدارة لإنشاء وتعديل وتنسيق أي روم
CH_PUNISH_LOG = "🔨・punish-log-سجل-العقوبات"
CH_SERVER_LOG = "👁️・server-log-سجل-السيرفر"
CH_ADMIN_VOICE = "🔊・staff-voice-فويس-الإدارة"

# روم الإبقاء اللي بيسيبه /wipe عشان تكتب فيه /setup (بيتمسح بعد البناء)
SETUP_CHANNEL = "🔧・setup"

# روم الإحصائيات — صوتي بيتحدّث لوحده (أعضاء + متصلين)
CH_STATS = "👥・الأعضاء | Members"
STATS_INTERVAL = 300           # تحديث كل 5 دقايق — بعيد عن حدود ديسكورد في تعديل الأسماء

# ══════════════════════ أنظمة التنشيط ══════════════════════
INTRO_XP_BONUS = 50            # مكافأة أول تعريف في روم كسر الجليد
DAILY_BASE_XP = 30             # مكافأة /daily اليومية: الأساس
DAILY_STEP_XP = 15             # +15 خبرة لكل يوم متواصل (الستريك)
DAILY_MAX_XP = 150             # سقف المكافأة اليومية
DAILY_POLL_HOUR = 20           # ساعة التصويت اليومي (8 مساءً بتوقيت مصر Africa/Cairo)

# رانكات /team (البحث عن فريق) — (أيقونة، الاسم)
LFG_RANKS = [
    ("🔥", "محترف | Pro"), ("🎯", "متوسط | Mid"),
    ("🌱", "مبتدئ | Casual"), ("🎲", "أي مستوى | Any rank"),
]

# أسئلة التصويت اليومي — بتتدور بالترتيب (بدون أي شبه قمار)
DAILY_POLLS = [
    ("مين أحسن لعبة في السيرفر؟ | Best game on the server?", [
        ("VALORANT", "🎯"), ("PUBG MOBILE", "🪖"), ("CALL OF DUTY", "💣"),
        ("GTA V", "🚗"), ("EA SPORTS FC", "⚽"), ("FORTNITE", "🛡️"),
        ("FREE FIRE", "🔥"), ("MINECRAFT", "⛏️")]),
    ("أحسن وقت للعب مع بعض؟ | Best time to squad up?", [
        ("بعد الفجر", "🌅"), ("بعد المدرسة/الشغل", "🌆"),
        ("بالليل", "🌙"), ("الويكند", "📅")]),
    ("أهم حاجة في الأعضاء؟ | What matters most in a member?", [
        ("الاحترام", "🤝"), ("الحماية", "🛡️"), ("النشاط", "⚡"),
        ("الروح الكوميدية", "😂")]),
    ("نضيف إيه للسيرفر؟ | What should we add next?", [
        ("بطولات أكتر", "🏆"), ("إيفنتات صوتية", "🎙️"),
        ("مسابقات خبرة", "📈"), ("روومات ذكية أكتر", "🎮")]),
    ("أحسن حاجة في الروومات الذكية؟ | Best part of smart rooms?", [
        ("بتتعمل بضغطة", "⚡"), ("بتتحذف لوحدها", "🧹"),
        ("سكواد اللعبة تلقائي", "🎯"), ("شات + فويسين مع بعض", "💬")]),
]

# ── الروومات الذكية (Smart Rooms) — رومات مؤقتة كاملة تتولد بالضغطة ──
# ضغطة زر → اختار النوع (لعب/دردشة/سينما) → لو لعبة اختار اللعبة →
# بتتعمل روم كاملة (شات + فويسين) باسم اللعبة وأيقونتها، وبتتحذف
# لوحدها أول ما الفويس يفضى — صفر رومات مهجورة.
CH_SMART_ROOM = "🏠・smart-rooms-روومات-ذكية"   # روم لوحة إنشاء الروومات الذكية (شات + فويسين)
SMART_EMPTY_GRACE = 10     # ثواني بعد ما الفويس يفضى ← حذف تلقائي (على طول تقريبًا)
SMART_MIN_LIFE = 90        # روم محدش دخل فويسها خالص بتتحذف بعد كده (ضد المهجور)
SMART_COOLDOWN = 45        # ثواني بين كل إنشاء وآخر لنفس العضو
SMART_MAX_PER_OWNER = 1    # روم واحدة نشطة لكل صاحب
SMART_MAX_ACTIVE = 12      # أقصى رومات ذكية نشطة في السيرفر
SMART_GAME_SQUADS = {      # حد السكواد التلقائي لكل لعبة (0 = بلا حدود)
    "VALORANT": 5, "PUBG MOBILE": 4, "CALL OF DUTY": 4, "GTA V": 8,
    "EA SPORTS FC": 2, "FORTNITE": 4, "FREE FIRE": 4, "MINECRAFT": 8,
    "ROCKET LEAGUE": 3, "LEAGUE OF LEGENDS": 5,
}
SMART_HANGOUT = ("💬", "دردشة", "Hangout")   # (أيقونة، عربي، إنجليزي)
SMART_CINEMA = ("🎬", "سينما", "Cinema")

# فلاتر لطيفة (مسح فقط بدون كتم)
CAPS_MAX_RATIO = 0.72          # أكتر من72% حروف لاتينية كبيرة
CAPS_MIN_LEN = 14
EMOJI_MAX = 12                 # أكتر من12 إيموجي في رسالة

# قنوات ساحة الألعاب الموحدة — واضحة بالعربي والإنجليزي (بدون روم بحث عن فريق)
CH_GAME_PLAY = "🎮・play-ابدأ-اللعب"          # لوحة إنشاء روومات الألعاب + نفس آخر روم + استئذان
CH_GAME_JOIN = "➕・join-to-play-ادخل-للعب"   # دخول فوري = يقرأ لعبتك وينقلك لرومك فورًا
GAM_CHAT = "💬・gaming-chat-شات-الألعاب"
GAM_NEWS = "📰・gaming-news-أخبار-الألعاب"    # قناة ثابتة لأخبار الألعاب (قراءة فقط للأعضاء)
GAM_CLIPS = "🎬・clips-لقطات-الألعاب"         # قناة ثابتة للقطات وفيديوهات الألعاب
GAM_LFG = GAM_CHAT                            # تم إلغاء روم البحث عن فريق بالكامل (مرجع داخلي للتوافق)

# ── روومات الألعاب الذكية عند الطلب (Dynamic Game Rooms — Voice + Built-in Chat) ──
GAME_ROOM_EMPTY_GRACE = 60     # مهلة 60 ثانية بعد خروج آخر لاعب قبل الحذف التلقائي
GAME_ROOM_ABANDON_LIFE = 90    # حذف الروم لو محدش دخلها خالص خلال 90 ثانية
GAME_ROOM_COOLDOWN = 15        # ثواني بين كل إنشاء وآخر لنفس العضو
GAME_ROOM_KNOCK_COOLDOWN = 45  # كولداون الاستئذان (Knock) ضد السبام
GAME_ROOM_RENAME_WINDOW = 600  # نافذة حد ديسكورد لتغيير الأسماء (10 دقائق)
GAME_ROOM_RENAME_MAX = 2       # أقصى تعديلين للاسم خلال 10 دقائق
GAME_ROOM_MAX_PER_OWNER = 1    # روم واحدة نشطة لكل مالك
GAME_ROOM_MAX_ACTIVE = 25      # أقصى عدد روومات ألعاب نشطة في السيرفر
# (أيقونة، الاسم الإنجليزي، الوصف العربي، الحد الافتراضي [None=عدد سكواد اللعبة / 0=مفتوح]، مقفول افتراضيًا؟)
GAME_ROOM_MODES = {
    "general": ("🌐", "General", "عام — مفتوح للجميع", 0, False),
    "squad":   ("⚔️", "Squad",   "سكواد — بعدد اللعبة", None, False),
    "trio":    ("🔺", "Trio",    "تريو — 3 لاعبين", 3, False),
    "duo":     ("✌️", "Duo",     "ديو — لاعبين فقط", 2, False),
    "solo":    ("🧍", "Solo",    "سولو — لاعب واحد", 1, True),
}
GAME_ROOM_STATUS_PRESETS = [
    ("🎯", "رانك Ranked • محتاجين لاعبين"),
    ("🔥", "لعب ودي Casual • الكل مرحّب"),
    ("🔇", "سولو Solo • تركيز"),
    ("🎙️", "مايك إجباري • Mic Required"),
    ("🏆", "تدريب ومنافسة • Scrims"),
]
# أنشطة ديسكورد الجماعية داخل الفويس (آمنة تمامًا بدون أي ألعاب قمار)
VOICE_ACTIVITIES = [
    ("youtube", "📺", "YouTube Watch Together", 880218394199220334),
    ("gartic",  "🎨", "Gartic Phone",           1007373802981822582),
    ("chess",   "♟️", "Chess in the Park",      832012774040141894),
    ("sketch",  "✏️", "Sketch Heads",           902271654783242291),
    ("putt",    "⛳", "Putt Party",             945737671223967745),
    ("letter",  "🔤", "Letter League",          879863686565621790),
]
# مطابقة أسماء الألعاب من نشاط ديسكورد (Presence) مع ألعاب السيرفر
GAME_ACTIVITY_ALIASES = {
    "valorant": ("🎯", "VALORANT"),
    "pubg": ("🪖", "PUBG MOBILE"),
    "pubg mobile": ("🪖", "PUBG MOBILE"),
    "pubg: battlegrounds": ("🪖", "PUBG MOBILE"),
    "call of duty": ("💣", "CALL OF DUTY"),
    "warzone": ("💣", "CALL OF DUTY"),
    "grand theft auto v": ("🚗", "GTA V"),
    "gta v": ("🚗", "GTA V"),
    "fivem": ("🚗", "GTA V"),
    "ea sports fc": ("⚽", "EA SPORTS FC"),
    "fc 24": ("⚽", "EA SPORTS FC"),
    "fc 25": ("⚽", "EA SPORTS FC"),
    "fc 26": ("⚽", "EA SPORTS FC"),
    "fifa": ("⚽", "EA SPORTS FC"),
    "fortnite": ("🛡️", "FORTNITE"),
    "free fire": ("🔥", "FREE FIRE"),
    "minecraft": ("⛏️", "MINECRAFT"),
    "rocket league": ("🚀", "ROCKET LEAGUE"),
    "league of legends": ("🐉", "LEAGUE OF LEGENDS"),
    "counter-strike 2": ("🔫", "CS2"),
    "counter-strike": ("🔫", "CS2"),
    "cs2": ("🔫", "CS2"),
    "apex legends": ("🦅", "APEX LEGENDS"),
    "overwatch 2": ("🦾", "OVERWATCH 2"),
    "roblox": ("🧱", "ROBLOX"),
}
# رومات أقسام الألعاب المنفصلة (لو فعّلت GAME_SECTIONS_SEPARATE)
GCH_CHAT = "💬・chat-شات-اللعبة"
GCH_LFG = "🤝・find-team-ابحث-عن-فريق"
GCH_CLIPS = "🎬・clips-لقطات"
# False = قسم ألعاب واحد موحد (الافتراضي — أقل تشتت) • True = قسم لكل لعبة
GAME_SECTIONS_SEPARATE = False

# قنوات قسم الستريمر
SCH_LIVE = "🔴・live-البث-المباشر"
SCH_YT = "🎬・videos-فيديوهات-يوتيوب"
SCH_FANS = "💬・fans-شات-المتابعين"
SCH_IDEAS = "📋・ideas-أفكار-المتابعين"

# ══════════════════════ المواصفات (Topic + Slowmode) ══════════════════════
CHANNEL_SPECS = {
    CH_TRAP:     ("⚠️ لا تكتب هنا أبدًا / DO NOT TYPE — أي رسالة = تايم آوت 7 أيام تلقائيًا\nكتابة هنا = هتخسر حسابك. دي مصيدة للمخترقين — والتحذير مثبت فوق", 0),
    CH_RULES:    ("📜 قوانين السيرفر بالعربي والإنجليزي — اقرؤه قبل أي شيء / Read the rules first", 0),
    CH_VERIFY:   ("✅ اضغط التفعيل واكتب كود الـ CAPTCHA — Press verify and solve the captcha", 0),
    CH_WELCOME:  ("🎉 أهلاً بالأعضاء الجدد / Welcome newcomers", 0),
    CH_ANNOUNCE: ("📢 إشعارات السيرفر — الإرسال للإدارة فقط / Staff announcements only", 0),
    CH_ROLES:    ("🎭 اختار جنسيتك أو رتبة جيمر، وقدّم يدويًا للستريمرز والبنات / Pick nation, Gamer, or apply", 5),
    CH_CHAT:     ("💬 الشات العام الشامل للجميع — احترام الجميع مطلوب / General chat for everyone", 3),
    CH_MEDIA:    ("🖼️ قناة ثابتة للصور والفيديوهات والميمز فقط — نص فاضي هيتمسح / Photos & videos only", 5),
    CH_SUGGESTIONS: ("💡 اكتب اقتراحك وهيتحول لكارت تصويت تلقائيًا / Ideas become vote cards", 10),
    CH_INTRO:    ("👋 عرّف نفسك: اسمك + بلدك + لعبتك المفضلة — أول تعريف = مكافأة خبرة! / Introduce yourself for an XP bonus", 10),
    CH_LEVELUP:    ("⭐ روم الترقيات — للقراءة فقط: كل من يصعد مستوى يتنبّه هنا / Read-only: level-ups announced here", 0),
    CH_CLAN_CHAT: ("⚔️ سرّي لرتبة الكلان فقط — Clan members & staff only", 3),
    CH_TOURNAMENTS: ("🏆 بطولات السيرفر — للقراءة فقط: التسجيل بأزرار الكروت / Read-only: sign up via card buttons", 30),
    CH_STREAM_YOUTUBE:  ("🔴 بثوث يوتيوب المباشرة — للقراءة فقط | YouTube Live Streams (Red)", 0),
    CH_STREAM_KICK:     ("🟢 بثوث كيك المباشرة — للقراءة فقط | Kick Live Streams (Green)", 0),
    CH_STREAM_TIKTOK:   ("⚫ بثوث تيك توك المباشرة — للقراءة فقط | TikTok Live Streams (Black)", 0),
    CH_STREAM_FACEBOOK: ("🔵 بثوث فيسبوك المباشرة — للقراءة فقط | Facebook Live Streams (Blue)", 0),
    CH_STREAM_TWITCH:   ("🟣 بثوث تويتش المباشرة — للقراءة فقط | Twitch Live Streams (Purple)", 0),
    CH_VOICE_MAIN: ("🔊 رومات صوتية عامة / Public voice rooms", 0),
    CH_AFK:      ("🔇 غرفة الغائبين مؤقتًا (AFK) — يتحول هنا تلقائيًا بعد 15 دقيقة سكون / Auto-AFK after 15 min", 0),
    CH_TEMP_VOICE: ("➕ ادخل وهيتعمل روم فويس بسيط باسمك — قفل/اسم/عدد من لوحة التحكم | Quick temp voice room", 0),
    CH_SHOP:     ("🛒 حماية المتجر المزدوجة: العرض للفل 5+ فقط والصفقات داخل تذكرة صفقة — النصب = حظر | Level 5+ & Deal Tickets only", 0),
    CH_TICKETS: ("🎫 افتح تذكرة دعم أو تقديم ستريمر/بنات أو تذكرة صفقة متجر | Open support, application or deal ticket", 0),
    CH_SMART_ROOM: ("🏠 اضغط الزر واعمل روم ذكية كاملة: شات + فويسين باسم لعبتك — "
                    "بتتحذف لوحدها لما تفضى | Press the button — full rooms, "
                    "auto-deleted when empty", 0),
    CH_ADMIN:    ("🔐 شات الإدارة — للإدارة فقط / Staff only", 0),
    CH_ADMIN_ROOMS: ("🛠️ لوحة الإدارة: إنشاء أو تعديل أو حذف أي روم وتنسيق محتواها تلقائيًا | Staff Room Manager", 0),
    CH_PUNISH_LOG: ("🔨 كل عقوبة تتسجل هنا / Every punishment logged here", 0),
    CH_SERVER_LOG: ("👁️ دخول وخروج وتعديل وحذف الرسايل / Joins, leaves, edits, deletes", 0),
    CH_ADMIN_VOICE: ("🔊 فويس الإدارة / Staff voice", 0),
    CH_GAME_PLAY: ("🎮 اختار لعبتك والوضع (عام General / سكواد Squad / تريو Trio / ديو Duo / سولو Solo) — الروم الصوتي بشاته بتتولد فورًا وتختفي بعد 60ث من خروج آخر لاعب", 0),
    CH_GAME_JOIN: ("➕ ادخل وهيتولد روم صوتي باسم اللعبة اللي فاتحها تلقائيًا وتتنقل جواه | Auto-detect game & create voice room", 0),
    GAM_CHAT:    ("💬 شات الألعاب العام — كل الألعاب في مكان واحد / All games, one chat", 3),
    GAM_NEWS:    ("📰 قناة ثابتة لأخبار الألعاب والتحديثات — للقراءة فقط | Gaming News (Read-only)", 0),
    GAM_CLIPS:   ("🎬 قناة ثابتة للقطات وفيديوهات الألعاب فقط — Media only / نص فاضي يتمسح", 5),
    GCH_CHAT:    ("💬 شات اللعبة — Keep it friendly / ممنوع سبام", 3),
    GCH_CLIPS:   ("🎬 لقطات وفيديوهات فقط — Media only / نص فاضي يتمسح", 5),
}

# الرومات اللي الأعضاء العاديين بيقراوها بس (الكتابة للإدارة/أزرار البوت)
READONLY_CHANNELS = [
    CH_SHOP, CH_ANNOUNCE, CH_LEVELUP, CH_TOURNAMENTS, GAM_NEWS,
    CH_STREAM_YOUTUBE, CH_STREAM_KICK, CH_STREAM_TIKTOK,
    CH_STREAM_FACEBOOK, CH_STREAM_TWITCH,
]

# رومات عامة لازم صلاحياتها تجي من القسم مباشرة (مفيش channel-level
# overwrites للأعضاء) — /fixperms بيشيل أي قفل غربي بيقع عليها
INHERIT_CHANNELS = [CH_CHAT, CH_INTRO, CH_MEDIA,
                    CH_SUGGESTIONS, CH_SMART_ROOM,
                    GAM_CHAT, GAM_CLIPS]

# ══════════════════════ إعدادات المنظومة (Auto-Shield) ══════════════════════
TRAP_TIMEOUT_DAYS = 7

SPAM_RATE_COUNT = 5          # 5 رسايل
SPAM_RATE_WINDOW = 4.0       # في 4 ثوانٍ
SPAM_DUP_COUNT = 3           # نفس الرسالة 3 مرات
SPAM_MENTION_COUNT = 5       # 5 منشن فأكثر في رسالة واحدة
SPAM_FIRST_TIMEOUT_MIN = 60  # أول مخالفة: تايم آوت ساعة
SPAM_REPEAT_HOURS = 24       # تكرار خلال 24 ساعة → حظر نهائي + مسح رسايله

MASS_SPAM_ATTACKERS = 3      # 3 مهاجمين مختلفين
MASS_SPAM_WINDOW = 15.0      # خلال 15 ثانية → وضع طوارئ
LOCKDOWN_RELEASE_SECONDS = 900   # مراقب الطوارئ: 15 دقيقة هدوء تام = فك تلقائي

JOIN_RAID_COUNT = 6          # 6 حسابات
JOIN_RAID_WINDOW = 15.0      # خلال 15 ثانية → طوارئ + حظر المشبوهين
MIN_ACCOUNT_AGE_DAYS = 7     # حساب أقل من 7 أيام = مشبوه أثناء الطوارئ

ANTINUKE_OPS = 3             # 3 عمليات حذف/طرد/حظر
ANTINUKE_WINDOW = 60         # خلال دقيقة → سحب كل الرتب + تايم آوت 7 أيام
NUKE_TIMEOUT_DAYS = 7         # مدة تايم آوت الـ Anti-Nuke

INVITE_REPEAT_WINDOW = 3600  # تكرار رابط دعوة خلال ساعة → تايم آوت 24 ساعة
INVITE_TIMEOUT_HOURS = 24

LIVE_COOLDOWN_SECONDS = 4 * 3600     # /live كل 4 ساعات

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
PLATFORM_CHANNELS = {                # قناة البث المخصصة لكل منصة
    "youtube":  CH_STREAM_YOUTUBE,
    "kick":     CH_STREAM_KICK,
    "tiktok":   CH_STREAM_TIKTOK,
    "facebook": CH_STREAM_FACEBOOK,
    "twitch":   CH_STREAM_TWITCH,
}
# ألوان سريعة جاهزة لاستخدامها في لوحة إدارة الرومات وتنسيق المحتوى
PRESET_COLORS = {
    "red":    ("🔴 أحمر | Red",      0xFF0000),
    "green":  ("🟢 أخضر | Green",    0x53FC18),
    "black":  ("⚫ أسود | Black",    0x111111),
    "blue":   ("🔵 أزرق | Blue",     0x1877F2),
    "purple": ("🟣 بنفسجي | Purple", 0x9146FF),
    "gold":   ("🟡 ذهبي | Gold",     0xF1C40F),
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
# (بيمسك الكتابة المفككة: "ك س م ك" ← "كسمك")
PROFANITY_AR_SUB = ["كسامر", 
    "كسمك", "كس أمك", "كس اختك", "نيكك", "نيك أمك", "نيك اختك",
    "متناك", "متناكه", "قحبه", "قحاب", "قحبات", "شرموط", "شرموطه", "شرمايط",
    "منايك", "معرص", "معرسه", "يبنط", "يبهن",
    "ابن القحبه", "ابن الكلب", "ابن الوسخه", "خنزير", "خنازير",
    "زبيله", "يا حيوان",
    "يلعنك", "يلعن شرفك", "يلعن دينك", "يلعن",
    "يخرب بيت", "يخرب بيتكم", "تفهك",
]
# كلمات قصيرة: تُقارن ككلمة كاملة بس (عشان مفيش أخطاء زي "أكس بوكس")
# ✍️ ضيف كلماتك هنا بين علامتي التنصيص مفصولة بفويلة — والبوت يمسكها تلقائيًا
PROFANITY_AR_WORD = [ "خرا", "خراا", "خرااا", "طيز", "طيزك", "نني", "خانثي", "خنثي", "عاهرة", 
    "كس", "زب", "زبك", "كسك", "نيك", "منيك", "عرص", "طز", "تف",
    "كلب", "زبي", "كسم", "خره", "خرة", "اكسك", "فوك",
]
# إنجليزي: حدود كلمة + السماح بدل الرموز (f*ck, f0ck, f u c k)
PROFANITY_EN = ["fvck", 
    "fuck", "fucking", "fucked", "fucker", "fuk", "shit", "shitty", "shithead",
    "bitch", "bitches", "bastard", "cunt", "pussy", "dick", "cock",
    "whore", "slut", "sluts", "slutty", "ass", "asshole", "arse", "arsehole",
    "nigger", "nigga", "faggot", "fag", "retard", "retarded",
    "motherfucker", "wanker", "bollocks", "twat", "dipshit", "dumbass",
    "jackass", "scumbag", "prick", "knobhead", "stfu",
    # كتابة عربية بالإنجليزي
    "ksmk", "ksemk", "5ara", "7mar", "7omar", "fok",
]

# ══════════════════════ روابط احتيال/دعوات ══════════════════════
SCAM_PATTERNS = [
    r"free.?nitro", r"\bnitro.?free\b", r"discord.?nitro.?free",
    r"steamcommunity\.com/gift", r"claim.?your.?nitro", r"gift.?card.?free",
    r"niter.?discord", r"discorcl", r"dlscord",
]
INVITE_PATTERNS = [
    r"discord(?:app)?\.com/invite/", r"discord\.gg/",
    r"dsc\.gg/", r"invite\.gg/", r"discord\.me/",
]
# السلو مود التلقائي — الرومات اللي بيتراقب ضغطها (اسم الروم = نفس المفتاح)
AUTO_SLOW_NAMES = [CH_CHAT, GAM_CHAT, GCH_CHAT]
AUTO_SLOW_RULES = [(40, 5), (20, 3)]   # (رسائل/دقيقة → ثواني slowmode) — تنازلي
AUTO_SLOW_INTERVAL = 60

MEDIA_ONLY_CHANNELS = [CH_MEDIA, GAM_CLIPS, GCH_CLIPS]
SUGGESTIONS_CHANNEL = CH_SUGGESTIONS

# ══════════════════════ نصوص ثنائية اللغة (AR | EN) ══════════════════════
DM_TRAP_TEXT = (
    "🚨 **تنبيه أمني عاجل / Security Alert**\n\n"
    "عندك رسالة في روم `لا-تكتب` — ده **مصيدة للمخترقين**. أي حد يكتب هناك حسابه بيتسرق.\n"
    "اتصرف دلوقتي:\n"
    "1️⃣ غيّر باسورد حسابك فورًا من Settings → Devices → Log out all sessions.\n"
    "2️⃣ فعّل التحقق بخطوتين (2FA) من الإعدادات.\n"
    "3️⃣ متصورش QR codes ولا تفتح روابط غريبة.\n\n"
    "───────────────\n"
    "You typed in the **decoy channel** — that channel is a **hacker trap**.\n"
    "Do this NOW:\n"
    "1️⃣ Change your password immediately and log out all sessions.\n"
    "2️⃣ Enable Two-Factor Authentication (2FA).\n"
    "3️⃣ Never scan unknown QR codes or open suspicious links.\n\n"
    "⏱️ You received a 7-day timeout for your own protection."
)

VERIFY_SUCCESS = (
    "### ✅ **تم التحقق — أهلاً بيك في البيت!**\n"
    f"> 💬 الشات العام مفتوح ليك: `{CH_CHAT}`\n"
    f"> 🎭 اختار جنسيتك أو رتبة **جيمر** (أو قدّم للستريمرز/البنات) من `{CH_ROLES}`.\n"
    "-# Verified — welcome aboard! General chat & roles are now unlocked."
)


def trap_warning_embed():
    """التحذير الثابت جوه روم المصيدة — باللغتين + صورة warning.gif."""
    import discord
    e = discord.Embed(
        title="🚨 مصيدة أمنية — لا تكتب هنا | 𝗧𝗛𝗜𝗦 𝗜𝗦 𝗔 𝗧𝗥𝗔𝗣",
        description=(
            "### ⛔ **العربي — تحذير فوري**\n"
            f"> الروم دي **مصيدة أمنية للمخترقين** — ممنوع الكتابة هنا نهائيًا.\n"
            f"> أي رسالة هنا = **تايم آوت 7 أيام تلقائيًا** لحماية حسابك.\n"
            f"> كلامك كله في **`{CH_CHAT}`**.\n\n"
            "### ⛔ **𝗘𝗻𝗴𝗹𝗶𝘀𝗵 — 𝗦𝗲𝗰𝘂𝗿𝗶𝘁𝘆 𝗗𝗲𝗰𝗼𝘆**\n"
            f"> Never type here — any message = **automatic 7-day timeout**.\n"
            f"> Head to **`{CH_CHAT}`** instead.\n"
            "-# Staff only • أي رسالة من عضو = حجر أمني تلقائي"),
        color=0xE74C3C, timestamp=discord.utils.utcnow())
    e.set_footer(text="الإدارة بس اللي ليها صلاحية الكلام هنا | Staff can type here only")
    return e

NATION_TIP_AR = f"💬 روح `{CH_CHAT}` — السيرفر كله هناك!"
NATION_TIP_EN = f"💬 Welcome! Head to `{CH_CHAT}` — our unified general chat!"

def gate_embed():
    import discord
    e = discord.Embed(
        title="🚪 بوابة التحقق الذكية | 𝗩𝗘𝗥𝗜𝗙𝗜𝗖𝗔𝗧𝗜𝗢𝗡 𝗚𝗔𝗧𝗘",
        description=(
            "### ✅ **تفعيل عضويتك في 5 ثوانٍ**\n"
            "> اضغط **تفعيل عضويتي** واكتب كود الـ `CAPTCHA` المكوّن من **4 أرقام**.\n"
            "> للحماية من البوتات المخترقة — بعد التفعيل هتظهر لك كل رومات السيرفر.\n\n"
            "### ✅ **𝗘𝗻𝗴𝗹𝗶𝘀𝗵**\n"
            "> Press **Verify** and enter the 4-digit `CAPTCHA` code to unlock the server.\n"
            "-# Auto-Shield Active • حماية تلقائية ضد الروابط والسبام"),
        color=0x2ECC71, timestamp=discord.utils.utcnow())
    e.set_footer(text="ممنوع الروابط الاحتيالية ودعوات السيرفرات التانية — "
                      "البوت بيمسحها وبيحظر صاحبها تلقائيًا | "
                      "Scam links & invites are auto-deleted + banned")
    return e


def rules_embed():
    import discord
    e = discord.Embed(
        title="📜 دستور السيرفر | 𝗦𝗘𝗥𝗩𝗘𝗥 𝗖𝗛𝗔𝗥𝗧𝗘𝗥",
        color=0xF1C40F, timestamp=discord.utils.utcnow())
    e.set_author(name=f"{SERVER_NAME} — قوانين البيت | House Rules")
    e.description = (
        "### ✦ **البيت ليه أصول… وأصوله هنا واضحة.**\n"
        "> قراءة واحدة = **30 ثانية** تحفظ حقك وحق غيرك.\n"
        "-# A home has rules — one quick read keeps everyone safe.")
    e.add_field(
        name="1️⃣ الاحترام مقدّم على الكل | Respect Above All",
        value=(
            "• ممنوع سب أو تنمر أو تجريح — **لأي دين ولا جنسية ولا شكل ولا صوت ولا لون**\n"
            "• الاختلاف مباح… **الإهانة ممنوعة**\n"
            "• ↳ الجزاء: `تنبيه ➜ كتم ➜ حظر` حسب التكرار\n"
            "*No hate speech of any kind — warn ➜ mute ➜ ban.*"),
        inline=False)
    e.add_field(
        name="2️⃣ الكلام النظيف | Clean Talk",
        value=(
            "• الفلتر المتدرج بيمسح الشتيمة فورًا + **تحذير + طرد من الفويس** + كتم متصاعد\n"
            f"• التصعيد: `{PROFANITY_TIMEOUT_MIN} دقيقة ➜ 15 دقيقة ➜ ساعة ➜ يوم ➜ 3 أيام ➜ 7 أيام`\n"
            f"• مع التكرار (من المخالفة {PROFANITY_STRIP_VERIFIED_STRIKE}): **سحب رتبة {VERIFIED_ROLE}**\n"
            "*Progressive auto-filter: delete + warn + voice kick + escalating timeout + Verified removal.*"),
        inline=False)
    e.add_field(
        name="3️⃣ لا سبام ولا نشر | No Spam, No Ads",
        value=(
            "• ممنوع تكرار الرسايل أو النشر أو الدعوات **بدون إذن الإدارة**\n"
            "• الروابط الاحتيالية والدعاوات = `مسح + حظر تلقائي`\n"
            "• الرومات الخاصة بالصور (ميديا/لقطات): **صورة أو فيديو بس** — النص الفاضي بيتمسح\n"
            "*No spam/invites — scam links are auto-banned.*"),
        inline=False)
    e.add_field(
        name="4️⃣ السوق: حماية مزدوجة | Dual-Protected Market",
        value=(
            f"• **حماية مزدوجة:** عرض الخدمات للمستوى **{SHOP_MIN_LEVEL}+** فقط + كل عملية تتم عبر **🤝 تذكرة صفقة**\n"
            "• خدمة حقيقية بسعر واضح — **النصب = حظر دائم + سحب كل الرتب**\n"
            "• فتح تذاكر للعب = `كتم مؤقت`\n"
            f"*Dual protection: Level {SHOP_MIN_LEVEL}+ to list + Deal Ticket for every trade. Scam = permanent ban.*"),
        inline=False)
    e.add_field(
        name="5️⃣ الرومات والصوت | Rooms & Voice",
        value=(
            f"• **اصنع رومك**: ادخل `{CH_TEMP_VOICE}` فيتعمل روم خاص بيك — قفله، سمّيه، وانقل اللي تحب\n"
            "• في الصوت: ممنوع الصوت المزعج أو تقطيع الرومات\n"
            f"• اقتراحك في `{CH_SUGGESTIONS}` = كارت تصويت تلقائي + ثريد نقاش\n"
            "*Your temp room, your rules — no voice trolling.*"),
        inline=False)
    e.add_field(
        name="6️⃣ رتبك بتحكي قصتك | Your Roles Tell Your Story",
        value=(
            f"• الترقية بالخبرة وحدها: {ACTIVE_ROLE} **(5)** ➜ "
            f"{BROTHER_ROLE} **(15)** ➜ {LEGEND_ROLE} **(30)**\n"
            f"• بالتقديم في `{CH_TICKETS}`: {CLAN_ROLE} • {PRINCESS_ROLE} • {STREAMER_ROLE}\n"
            f"• {VIP_ROLE} بالمنح الإداري فقط\n"
            "• **رتب الإدارة لا تُمنح بالطلب أبدًا — تُكسب بالمسؤولية**\n"
            "*Levels are earned by activity — staff roles are earned by duty.*"),
        inline=False)
    e.add_field(
        name="7️⃣ حقك في الاستئناف | Your Right to Appeal",
        value=(
            f"• أي عقوبة تقدر تعتراض عليها من `{CH_TICKETS}` → زر `⚖️ استئناف عقوبة`\n"
            "• قرارات الإدارة نهائية **بعد المراجعة** — والاحترام شرط الحوار\n"
            "*Appeal any punishment via tickets — staff decisions are final after review.*"),
        inline=False)
    e.set_footer(text=(
        "🇬🇧 English digest: Respect first • No spam/scams/gambling • "
        "Auto-mute 2 min for swearing • Market = real services only • "
        "Levels 5/15/30 • Appeals via tickets • Staff decisions final."))
    return e

def welcome_text(member_mention):
    return (
        f"🎉 أهلاً {member_mention} في سيرفر {SERVER_NAME}! | Welcome!\n"
        f"➡️ ابدأ من `{CH_VERIFY}` عشان تفعّل عضويتك | Start at `{CH_VERIFY}` to verify"
    )

def verify_success_embed():
    import discord
    return discord.Embed(title="✅ تم التحقق بنجاح | Verified",
                         description=VERIFY_SUCCESS, color=0x2ECC71)

def lockdown_alert(title, desc, color=0xE74C3C):
    import discord
    e = discord.Embed(title=title, description=desc, color=color,
                      timestamp=discord.utils.utcnow())
    e.set_footer(text="وضع الطوارئ يتفك تلقائيًا بعد 15 دقيقة هدوء تام | Auto-release after 15 min quiet")
    return e

# ══════════════════════ تنسيق ديسكورد الاحترافي (Bold + Headers + Subtext + Blockquote) ══════════════════════
_BOLD_SANS_MAP = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789",
    "𝗔𝗕𝗖𝗗𝗘𝗙𝗚𝗛𝗜𝗝𝗞𝗟𝗠𝗡𝗢𝗣𝗤𝗥𝗦𝗧𝗨𝗩𝗪𝗫𝗬𝗭𝗮𝗯𝗰𝗱𝗲𝗳𝗴𝗵𝗶𝗷𝗸𝗹𝗺𝗻𝗼𝗽𝗾𝗿𝘀𝘁𝘂𝘃𝘄𝘅𝘆𝘇𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵"
)


def to_bold_unicode(text: str) -> str:
    """تحويل الأحرف اللاتينية والأرقام لخط مضلّع سميك أنيق (Bold Sans Unicode)."""
    return (text or "").translate(_BOLD_SANS_MAP)


def format_discord_showcase(title: str, body: str, color: int = 0x5865F2,
                            subtitle: str = "", footer: str = ""):
    """منسّق ديسكورد الإبداعي: عناوين ### + Bold + Blockquote > + Subtext -# + فواصل أنيقة."""
    import discord
    lines = []
    if subtitle:
        lines.append(f"> **{subtitle}**")
        lines.append("╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈")
    raw_lines = [ln.rstrip() for ln in (body or "").splitlines()]
    formatted = []
    for ln in raw_lines:
        s = ln.strip()
        if not s:
            formatted.append("")
        elif s.startswith(("#", ">", "-", "*", "•", "▪")):
            formatted.append(s)
        else:
            formatted.append(f"• **{s}**" if len(s) <= 70 else s)
    if formatted:
        lines.append("\n".join(formatted))
    lines.append(f"\n-# ✦ {SERVER_NAME} • تنسيق تلقائي ذكي")
    desc = "\n".join(lines)[:4000]
    e = discord.Embed(
        title=f"✦ {to_bold_unicode(title)}"[:256],
        description=desc,
        color=color,
        timestamp=discord.utils.utcnow())
    if footer:
        e.set_footer(text=footer[:2048])
    return e


# ══════════════════════ مساعدات نصوص الأوامر ══════════════════════
HELP_SECTIONS = [
    (1, "🌍 للجميع | 𝗘𝗩𝗘𝗥𝗬𝗢𝗡𝗘", [
        ("/profile", "مستواك وخبرتك | Your level & XP"),
        ("/daily", "🎁 مكافأة يومية متصاعدة بالاستمرار | Daily streak reward"),
        ("/leaderboard", "لوحة الشرف (كل الأوقات/الشهر) | Top players"),
        ("/invites", "دعواتك وترتيب الدعاة | Your invites"),
        ("/myroom", "🎛️ لوحة تحكم رومك الذكية | Your smart room"),
        ("/gameroom", "🎮 لوحة تحكم روم اللعبة الصوتي | Your active game room"),
        ("/help", "دليل الأوامر حسب رتبتك | Rank-aware help"),
        ("زر يمين على أي رسالة", "🚨 إبلاغ سري للإدارة | Right-click → Report"),
    ]),
    (2, "🛡️ الإشراف | Moderation", [
        ("/warn • /warnings • /clearwarn", "إنذارات | Warnings"),
        ("/mute • /unmute", "كتم مؤقت | Timeout"),
        ("/clear", "مسح رسايل | Purge"),
        ("/lock • /unlock • /slowmode", "قفل الرومات | Channel control"),
    ]),
    (3, "⚖️ قيادة | Leadership", [
        ("/kick", "طرد | Kick"),
        ("/giverank • /takerank", "منح/سحب رتب | Ranks"),
        ("/announce", "إعلان | Announce"),
        ("/managerooms", "🛠️ لوحة إنشاء وتعديل وتنسيق الرومات | Room Manager"),
        ("/tournament", "🏆 بطولة مصغرة بأزرار تسجيل | Mini tournament"),
        ("/streamer add|remove|list", "إدارة الستريمرز | Streamers"),
        ("/live", "بث مباشر (كل 4 ساعات) | Go live"),
    ]),
    (4, "🛡️ إدارة عليا | Senior", [
        ("/ban", "حظر نهائي | Ban"),
        ("/raidmode", "وضع الطوارئ يدويًا | Manual lockdown"),
        ("/setup • /fixperms", "بناء وإصلاح السيرفر | Build & repair"),
    ]),
    (5, "👑 المؤسس | Founder", [
        ("/wipe", "مسح كل شيء (خطر) | Nuclear wipe"),
    ]),
]
