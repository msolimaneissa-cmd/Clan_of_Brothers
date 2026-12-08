"""Static design invariants; not evidence of live Discord state."""
import config as C


def test_category_and_channel_aliases_are_intentional():
    assert C.CAT_CLAN == C.CAT_STREAMS
    assert C.CAT_VOICE == C.CAT_GAMING
    assert C.CH_ENGLISH_CHAT == C.CH_CHAT
    assert len(C.MAIN_CATEGORIES) == len(set(C.MAIN_CATEGORIES))
    assert C.MAIN_CATEGORIES.index(C.CAT_NEWS) < C.MAIN_CATEGORIES.index(C.CAT_STREAMS)
    assert C.MAIN_CATEGORIES.index(C.CAT_STREAMS) < C.MAIN_CATEGORIES.index(C.CAT_GENERAL)
    assert C.MAIN_CATEGORIES.index(C.CAT_GAMING) + 1 == C.MAIN_CATEGORIES.index(C.CAT_ROB_RUN)
    assert C.MAIN_CATEGORIES.index(C.CAT_ROB_RUN) < C.MAIN_CATEGORIES.index(C.CAT_SHOP)
    assert C.CH_CLAN_CHAT != C.CH_CHAT
    assert C.CH_CLAN_CHAT in C.CHANNEL_SPECS


def test_role_hierarchy_and_staff_dangerous_permission_policy():
    hierarchy = C.ROLE_HIERARCHY
    assert len(hierarchy) == len(set(hierarchy))
    assert hierarchy[:5] == [C.FOUNDER_ROLE, C.CO_FOUNDER_ROLE, C.HEAD_ADMIN_ROLE,
                             C.MODERATOR_ROLE, C.SUPPORT_ROLE]
    assert hierarchy.index(C.GAMER_ROLE) < hierarchy.index(C.VERIFIED_ROLE)
    prohibited = {'administrator', 'manage_guild', 'manage_roles', 'manage_channels',
                  'manage_webhooks', 'mention_everyone'}
    for name, _color, _hoist, permissions in C.STAFF_ROLE_DEFS:
        if name != C.FOUNDER_ROLE:
            assert prohibited.isdisjoint(permissions)
    assert not C.MENTIONABLE_ROLES
