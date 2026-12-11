"""Static design invariants; not evidence of live Discord state."""
import config as C


def test_category_and_channel_aliases_are_intentional():
    assert len(C.MAIN_CATEGORIES) == len(set(C.MAIN_CATEGORIES))
    assert C.MAIN_CATEGORIES.index(C.CAT_NEWS) < C.MAIN_CATEGORIES.index(C.CAT_STREAMS)
    assert C.MAIN_CATEGORIES.index(C.CAT_STREAMS) < C.MAIN_CATEGORIES.index(C.CAT_GENERAL)
    assert C.MAIN_CATEGORIES.index(C.CAT_GAMING) < C.MAIN_CATEGORIES.index(C.CAT_SHOP)
    assert C.MAIN_CATEGORIES.index(C.CAT_SHOP) < C.MAIN_CATEGORIES.index(C.CAT_OPS)
    # خطة 26 قناة: AFK قسم سفلي خاص (آخر قسم)، والقنوات الملغاة مش في المواصفات
    assert C.MAIN_CATEGORIES[-1] == C.CAT_AFK
    assert C.CH_CLAN_CHAT not in C.CHANNEL_SPECS          # دُمجت في general-chat
    assert C.CH_VOICE_MAIN not in C.CHANNEL_SPECS         # فويس ثابت مُلغى
    assert C.CH_TEMP_VOICE not in C.CHANNEL_SPECS
    assert C.CH_GAME_JOIN not in C.CHANNEL_SPECS
    assert C.CH_ADMIN_VOICE not in C.CHANNEL_SPECS
    assert C.GAM_CLIPS == C.CH_MEDIA                      # دمج اللقطات في media-hub
    assert C.CH_SMART_ROOM == "🏠・hangout-rooms"          # ترقية لوحة الغرف
    # أسماء الدمج/الترقية في خريطة الترقية — بأهدافها الصحيحة
    assert C.LEGACY_CHANNEL_RENAMES["⚔️・clan-chat"] == C.CH_CHAT
    assert C.LEGACY_CHANNEL_RENAMES["🎬・gaming-clips"] == C.CH_MEDIA
    assert C.LEGACY_CHANNEL_RENAMES["🏠・room-panel-legacy"] == C.CH_SMART_ROOM


def test_role_hierarchy_and_staff_dangerous_permission_policy():
    hierarchy = C.ROLE_HIERARCHY
    assert len(hierarchy) == len(set(hierarchy))
    # ⚙️ نظام الكلان تحت المؤسس مباشرة وقبل نائب المؤسس (ظهور مخفي hoist=False)
    assert hierarchy[0] == C.FOUNDER_ROLE
    assert hierarchy[1] == C.PRO_BOT_ROLE
    assert hierarchy.index(C.PRO_BOT_ROLE) < hierarchy.index(C.CO_FOUNDER_ROLE)
    assert hierarchy.index(C.CO_FOUNDER_ROLE) < hierarchy.index(C.HEAD_ADMIN_ROLE)
    assert hierarchy.index(C.HEAD_ADMIN_ROLE) < hierarchy.index(C.MODERATOR_ROLE)
    assert hierarchy.index(C.MODERATOR_ROLE) < hierarchy.index(C.SUPPORT_ROLE)
    assert hierarchy.index(C.GAMER_ROLE) < hierarchy.index(C.VERIFIED_ROLE)
    prohibited = {'administrator', 'manage_guild', 'manage_roles', 'manage_channels',
                  'manage_webhooks', 'mention_everyone'}
    for name, _color, _hoist, permissions in C.STAFF_ROLE_DEFS:
        if name != C.FOUNDER_ROLE:
            assert prohibited.isdisjoint(permissions)
    assert not C.MENTIONABLE_ROLES
    # رتبة البوت ورتبة البوتات مخفيتان من العمود اليمين
    pro_bot_def = next(d for d in C.SPECIAL_ROLE_DEFS if d[0] == C.PRO_BOT_ROLE)
    bots_def = next(d for d in C.SPECIAL_ROLE_DEFS if d[0] == C.BOTS_ROLE)
    assert pro_bot_def[2] is False
    assert bots_def[2] is False
    # كل رتبة بإيموجي مختلف — لا تكرار
    emojis = [name.split(" ┇ ")[0] for name, *_ in C.SPECIAL_ROLE_DEFS]
    staff_emojis = [name.split(" ┇ ")[0] for name, *_c, _h, _p in C.STAFF_ROLE_DEFS]
    all_emojis = emojis + staff_emojis
    assert len(all_emojis) == len(set(all_emojis)), f"duplicate role emojis: {all_emojis}"
