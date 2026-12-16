"""حراسة تعريب الأسماء: اتساق خرائط الترقية وبقاء الأسماء النشطة عربية بالكامل.

الهدف منع ارتداد الأخطاء الصامتة:
- قيمة قديمة في أي خريطة ترقية توجّه لاسم لاتيني متقاعد بدل الاسم العربي الحالي
  (كانت ستسبب رينيم ثم إنشاء قناة مكررة في /setup).
- اسم قديم يتعارض مع اسم نشط بقيمة مختلفة في الاسم نفسه.
- أسماء نشطة (أقسام/رتب/قنوات الخطة) ترجع تحتوي حروف لاتينية غير مقصودة.
"""
import re

import config as C

_LATIN_RX = re.compile(r"[A-Za-z]")


def _role_consts() -> set[str]:
    return {v for k, v in vars(C).items()
            if isinstance(v, str) and k.endswith("_ROLE")}


def _nation_roles() -> set[str]:
    return {C.nation_role_name(e, c) for e, c in C.ARAB_NATIONS + C.FOREIGN_NATIONS}


def _active_roles() -> set[str]:
    return set(C.ROLE_HIERARCHY) | _nation_roles() | set(C.GAME_ROLE_NAMES)


def _voice_consts() -> set[str]:
    return {C.CH_AFK, C.CH_STATS, C.CH_VOICE_MAIN, C.CH_TEMP_VOICE,
            C.CH_GAME_JOIN, C.CH_ADMIN_VOICE}


def _channel_targets() -> set[str]:
    consts = {v for k, v in vars(C).items()
              if isinstance(v, str) and (
                  k.startswith(("CH_", "GAM_", "GCH_", "SCH_")) or k == "SETUP_CHANNEL")}
    return consts | set(C.LEGACY_STREAM_ARCHIVE_CHANNEL_NAMES.values()) | set(C.CHANNEL_SPECS)


def _active_channel_names() -> set[str]:
    plan = {n for chs in C.CATEGORY_CHANNEL_PLAN.values() for n in chs}
    return plan | set(C.CHANNEL_SPECS)


# ── الأسماء القديمة من الجيل الثنائي (228a231) التي يجب أن تُرقّى للثوابت الحالية ──
_FROZEN_ROLE_REDIRECTS = {
    "⚡ ┇ متفاعل · 𝗔𝗰𝘁𝗶𝘃𝗲": "ACTIVE_ROLE",
    "🤖 ┇ البوتات · 𝗕𝗼𝘁𝘀": "BOTS_ROLE",
    "🦁 ┇ من الإخوة · 𝗕𝗿𝗼𝘁𝗵𝗲𝗿𝗵𝗼𝗼𝗱": "BROTHER_ROLE",
    "🔥 ┇ أخوة الكلان · 𝗖𝗹𝗮𝗻 𝗕𝗿𝗼𝘁𝗵𝗲𝗿": "CLAN_ROLE",
    "⚜️ ┇ نائب المؤسس · 𝗖𝗼-𝗙𝗼𝘂𝗻𝗱𝗲𝗿": "CO_FOUNDER_ROLE",
    "👑 ┇ المؤسس · 𝗙𝗼𝘂𝗻𝗱𝗲𝗿": "FOUNDER_ROLE",
    "🎮 ┇ لاعب · 𝗚𝗮𝗺𝗲𝗿": "GAMER_ROLE",
    "🛡️ ┇ رئيس الإدارة · 𝗛𝗲𝗮𝗱 𝗔𝗱𝗺𝗶𝗻": "HEAD_ADMIN_ROLE",
    "🌍 ┇ عالمي · 𝗜𝗻𝘁𝗲𝗿𝗻𝗮𝘁𝗶𝗼𝗻𝗮𝗹": "INTERNATIONAL_ROLE",
    "🌟 ┇ أسطورة الكلان · 𝗟𝗲𝗴𝗲𝗻𝗱": "LEGEND_ROLE",
    "⚔️ ┇ مشرف · 𝗠𝗼𝗱𝗲𝗿𝗮𝘁𝗼𝗿": "MODERATOR_ROLE",
    "🚚 ┇ ناقل الأعضاء · 𝗠𝗼𝘃𝗲𝗿𝘀": "MOVER_ROLE",
    "📢 ┇ إشعارات الأخبار · 𝗡𝗲𝘄𝘀": "NEWS_ROLE",
    "🔔 ┇ تنبيهات عامة · 𝗔𝗹𝗲𝗿𝘁𝘀": "PING_ROLE",
    "🌸 ┇ أميرات الكلان · 𝗟𝗮𝗱𝗶𝗲𝘀": "PRINCESS_ROLE",
    "⚙️ ┇ نظام الكلان · 𝗖𝗕 𝗣𝗿𝗼 𝗕𝗼𝘁": "PRO_BOT_ROLE",
    "🎥 ┇ صانع محتوى · 𝗦𝘁𝗿𝗲𝗮𝗺𝗲𝗿": "STREAMER_ROLE",
    "🎧 ┇ الدعم الفني · 𝗦𝘂𝗽𝗽𝗼𝗿𝘁": "SUPPORT_ROLE",
    "✅ ┇ عضو موثّق · 𝗩𝗲𝗿𝗶𝗳𝗶𝗲𝗱": "VERIFIED_ROLE",
    "🎯 ┇ محترف · 𝗩𝗲𝘁𝗲𝗿𝗮𝗻": "VETERAN_ROLE",
    "💎 ┇ نخبة السيرفر · 𝗩𝗜𝗣": "VIP_ROLE",
}

_FROZEN_CAT_REDIRECTS = {
    "🔇 ┇ AFK": "CAT_AFK",
    "🌐 ┇ Community": "CAT_COMMUNITY",
    "🎮 ┇ Gaming": "CAT_GAMING",
    "🚪 ┇ Gateway": "CAT_GATEWAY",
    "💬 ┇ General": "CAT_GENERAL",
    "📣 ┇ News & Achievements": "CAT_NEWS",
    "🔐 ┇ Staff Ops": "CAT_OPS",
    "🛒 ┇ Market & Support": "CAT_SHOP",
    "📺 ┇ Creators": "CAT_STREAMS",
}

_FROZEN_CHANNEL_REDIRECTS = {
    "🔐・staff-chat": "CH_ADMIN",
    "🛠️・manage-rooms": "CH_ADMIN_ROOMS",
    "🔇・afk": "CH_AFK",
    "📢・announcements": "CH_ANNOUNCE",
    "💬・general-chat": "CH_CHAT",
    "⌨️・commands": "CH_COMMANDS",
    "🎮・game-rooms": "CH_GAME_PLAY",
    "👋・introductions": "CH_INTRO",
    "🎟️・invites": "CH_INVITES",
    "⭐・level-ups": "CH_LEVELUP",
    "🖼️・media-hub": "CH_MEDIA",
    "🔨・punishment-log": "CH_PUNISH_LOG",
    "🎭・roles": "CH_ROLES",
    "📜・rules": "CH_RULES",
    "👁️・server-log": "CH_SERVER_LOG",
    "🛒・shop": "CH_SHOP",
    "🏠・hangout-rooms": "CH_SMART_ROOM",
    "👥・member-count": "CH_STATS",
    "💡・suggestions": "CH_SUGGESTIONS",
    "🎫・support-tickets": "CH_TICKETS",
    "✅・verify": "CH_VERIFY",
    "🎉・welcome": "CH_WELCOME",
    "💬・gaming-chat": "GAM_CHAT",
    "🎁・free-games": "GAM_FREE_GAMES",
    "📰・gaming-news": "GAM_NEWS",
    "💬・game-chat": "GCH_CHAT",
    "🎬・game-clips": "GCH_CLIPS",
    "💬・fans-chat": "SCH_FANS",
    "📋・content-ideas": "SCH_IDEAS",
    "🔴・live": "SCH_LIVE",
    "🎬・videos": "SCH_YT",
    "🔧・setup": "SETUP_CHANNEL",
}

_FROZEN_VOICE_REDIRECTS = {
    "🔇・afk": "CH_AFK",
    "👥・member-count": "CH_STATS",
}


def test_legacy_role_renames_target_current_roles_only():
    valid = _role_consts() | _nation_roles() | set(C.GAME_ROLE_NAMES)
    bad = {k: v for k, v in C.LEGACY_ROLE_RENAMES.items() if v not in valid}
    assert not bad, f"LEGACY_ROLE_RENAMES targets outside current roles: {bad}"


def test_legacy_category_renames_target_current_categories_only():
    bad = {k: v for k, v in C.LEGACY_CATEGORY_RENAMES.items()
           if v not in set(C.MAIN_CATEGORIES)}
    assert not bad, f"LEGACY_CATEGORY_RENAMES targets outside MAIN_CATEGORIES: {bad}"


def test_legacy_channel_renames_target_current_channels_only():
    valid = _channel_targets()
    bad = {k: v for k, v in C.LEGACY_CHANNEL_RENAMES.items() if v not in valid}
    assert not bad, f"LEGACY_CHANNEL_RENAMES targets outside current channels: {bad}"


def test_legacy_voice_renames_target_current_voice_constants_only():
    valid = _voice_consts()
    bad = {k: v for k, v in C.LEGACY_VOICE_RENAMES.items() if v not in valid}
    assert not bad, f"LEGACY_VOICE_RENAMES targets outside voice constants: {bad}"


def test_previous_bilingual_names_redirect_to_current_arabic_constants():
    assert C.LEGACY_ROLE_RENAMES.get("👑 ┇ المؤسس · 𝗙𝗼𝘂𝗻𝗱𝗲𝗿") == C.FOUNDER_ROLE
    assert C.LEGACY_CATEGORY_RENAMES.get("🎮 ┇ Gaming") == C.CAT_GAMING
    assert C.LEGACY_CHANNEL_RENAMES.get("💬・general-chat") == C.CH_CHAT
    # كل قيم الجيل السابق الثابتة يجب أن توجّه للثوابت الحالية
    failures = []
    for old, const in _FROZEN_ROLE_REDIRECTS.items():
        if C.LEGACY_ROLE_RENAMES.get(old) != getattr(C, const):
            failures.append(("role", old, const))
    for old, const in _FROZEN_CAT_REDIRECTS.items():
        if C.LEGACY_CATEGORY_RENAMES.get(old) != getattr(C, const):
            failures.append(("cat", old, const))
    for old, const in _FROZEN_CHANNEL_REDIRECTS.items():
        if C.LEGACY_CHANNEL_RENAMES.get(old) != getattr(C, const):
            failures.append(("chan", old, const))
    for old, const in _FROZEN_VOICE_REDIRECTS.items():
        if C.LEGACY_VOICE_RENAMES.get(old) != getattr(C, const):
            failures.append(("voice", old, const))
    assert not failures, f"stale redirects: {failures}"


def test_legacy_keys_never_collide_with_active_names():
    active_ch = _active_channel_names()
    assert not [(k, v) for k, v in C.LEGACY_CHANNEL_RENAMES.items()
                if k in active_ch and k != v]
    assert not [(k, v) for k, v in C.LEGACY_VOICE_RENAMES.items()
                if k in active_ch and k != v]
    active_roles = _active_roles()
    assert not [(k, v) for k, v in C.LEGACY_ROLE_RENAMES.items()
                if k in active_roles and k != v]
    active_cats = set(C.MAIN_CATEGORIES)
    assert not [(k, v) for k, v in C.LEGACY_CATEGORY_RENAMES.items()
                if k in active_cats and k != v]


def test_active_plan_categories_and_roles_are_arabic_only():
    for name in C.MAIN_CATEGORIES:
        assert not _LATIN_RX.search(name), f"category still has Latin: {name}"
    for name in C.ROLE_HIERARCHY:
        assert not _LATIN_RX.search(name), f"role still has Latin: {name}"
    for name in [n for chs in C.CATEGORY_CHANNEL_PLAN.values() for n in chs]:
        if name == C.CH_TRAP:
            continue  # قناة المصيدة لاتينية عمدًا لتمييزها
        assert not _LATIN_RX.search(name), f"plan channel still has Latin: {name}"


def test_current_voice_constants_are_arabic():
    assert not _LATIN_RX.search(C.CH_AFK)
    assert not _LATIN_RX.search(C.CH_STATS)
    assert C.LEGACY_VOICE_RENAMES["🔇・afk"] == C.CH_AFK
    assert C.LEGACY_VOICE_RENAMES["👥・member-count"] == C.CH_STATS
