"""Activity and progression behaviour using only synthetic Discord doubles."""
import atexit
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import discord

_dir = tempfile.TemporaryDirectory(prefix="cb-activity-progression-")
atexit.register(_dir.cleanup)
os.environ.setdefault("DB_FILE", os.path.join(_dir.name, "test.db"))

import bot  # noqa: E402
import config as C  # noqa: E402


def test_activity_uses_verbatim_name_without_fuzzy_game_list():
    member = SimpleNamespace(activities=[SimpleNamespace(type=discord.ActivityType.playing,
                                                           name='PUBG: Battlegrounds')])
    assert bot._gr_detect_member_game(member) == ('🎮', 'PUBG: Battlegrounds')
    member.activities = [SimpleNamespace(type=discord.ActivityType.listening, name='Some Music')]
    assert bot._gr_detect_member_game(member) is None
    member.activities = [SimpleNamespace(type=discord.ActivityType.playing, name='  ')]
    assert bot._gr_detect_member_game(member) is None
    assert bot._gr_match_game_name('My New Game') == ('🎮', 'My New Game')


def test_room_majority_uses_only_humans_and_casefolds_names():
    def player(uid, name, is_bot=False):
        return SimpleNamespace(id=uid, bot=is_bot, activities=[
            SimpleNamespace(type=discord.ActivityType.playing, name=name)])
    vc = SimpleNamespace(id=11, members=[player(1, 'Some Game'), player(2, 'some game'),
                                         player(3, 'Other'), player(4, 'Other', True)])
    with patch.dict(bot._GR_JOIN_ORDER, {11: {1: 1, 2: 2, 3: 3, 4: 4}}):
        assert bot._gr_majority_game(vc) == ('🎮', 'Some Game')


def test_curve_boundaries():
    assert C.LEVEL_XP_FACTOR == 100
    for level in range(1, 31):
        threshold = C.LEVEL_XP_FACTOR * level**2
        assert bot.level_of(threshold - 1) == level - 1
        assert bot.level_of(threshold) == level
        assert bot.next_level_xp(level - 1) == threshold


@pytest.mark.asyncio
async def test_base_role_retained_and_restored_when_advancing():
    class Role:
        def __init__(self, name): self.name = name
        def __lt__(self, other): return True
        def __ge__(self, other): return False
    base, target, lower = Role(C.GAMER_ROLE), Role(C.VETERAN_ROLE), Role(C.ACTIVE_ROLE)
    roles = {r.name: r for r in (base, target, lower)}
    member = SimpleNamespace(bot=False, guild=SimpleNamespace(me=SimpleNamespace(top_role=object())),
                             roles=[lower], add_roles=AsyncMock(), remove_roles=AsyncMock())
    with (patch.object(bot, '_compute_progression_rank', return_value=(target.name, 0, 0)),
          patch.object(bot, 'get_role', side_effect=lambda guild, name: roles.get(name))):
        await bot.grant_level_roles(member, 10)
    assert [call.args[0] for call in member.add_roles.await_args_list] == [base, target]
    assert member.remove_roles.await_args.args == (lower,)


@pytest.mark.asyncio
async def test_failed_upgrade_does_not_remove_existing_progression_role():
    class Role:
        def __init__(self, name): self.name = name
        def __lt__(self, other): return True
        def __ge__(self, other): return False
    base, target, lower = Role(C.GAMER_ROLE), Role(C.VETERAN_ROLE), Role(C.ACTIVE_ROLE)
    roles = {r.name: r for r in (base, target, lower)}
    member = SimpleNamespace(bot=False, guild=SimpleNamespace(me=SimpleNamespace(top_role=object())),
                             roles=[base, lower], add_roles=AsyncMock(side_effect=RuntimeError()),
                             remove_roles=AsyncMock())
    with (patch.object(bot, '_compute_progression_rank', return_value=(target.name, 0, 0)),
          patch.object(bot, 'get_role', side_effect=lambda guild, name: roles.get(name))):
        await bot.grant_level_roles(member, 10)
    member.remove_roles.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_higher_role_does_not_block_base_role():
    class Role:
        def __ge__(self, other): return False
    base = Role()
    member = SimpleNamespace(bot=False, guild=SimpleNamespace(me=SimpleNamespace(top_role=object())),
                             roles=[], add_roles=AsyncMock(), remove_roles=AsyncMock())
    with (patch.object(bot, '_compute_progression_rank', return_value=(C.VETERAN_ROLE, 0, 0)),
          patch.object(bot, 'get_role', side_effect=lambda guild, name: base if name == C.GAMER_ROLE else None)):
        assert await bot.grant_level_roles(member, 10) == [C.GAMER_ROLE]
    member.add_roles.assert_awaited_once()
    member.remove_roles.assert_not_awaited()
