"""Verification and CAPTCHA regression tests; mocked Discord only."""
import asyncio
import io
import sqlite3
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

import bot
from cogs.verification import Verification


@pytest.fixture(autouse=True)
def clear_captcha_state():
    bot._CAPTCHA_STATES.clear()
    yield
    bot._CAPTCHA_STATES.clear()


def member(uid=2, *, roles=None, bot_account=False):
    m = MagicMock(spec=discord.Member)
    m.id = uid
    m.bot = bot_account
    m.roles = roles or []
    m.add_roles = AsyncMock()
    return m


def interaction(user=None, *, guild=None, command='profile', response_done=False):
    if guild is None:
        guild = SimpleNamespace(id=1, member_count=1, members=[])
    response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), send_modal=AsyncMock(),
                               is_done=lambda: response_done)
    return SimpleNamespace(guild=guild, user=user or member(), command=SimpleNamespace(name=command),
                           response=response, followup=SimpleNamespace(send=AsyncMock()))


def button(view, name):
    return next(item for item in view.children if item.label and name in item.label)


def test_cog_initialization_and_gate_persistence():
    class SafeView(discord.ui.View):
        pass
    class SafeModal(discord.ui.Modal):
        pass
    cog = Verification({}, SafeView, SafeModal)
    assert cog.components.GateView.__module__ == 'cogs.verification'
    assert not cog.components._CAPTCHA_STATES
    async def run():
        instance = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        try:
            await instance.add_cog(bot._verification_subsystem)
            assert instance.get_cog('Verification') is bot._verification_subsystem
            bot._verification_subsystem.register_persistent_views(instance)
            gate = instance.persistent_views[0]
            assert isinstance(gate, bot._SafeView) and gate.is_persistent()
            assert [x.custom_id for x in gate.children] == ['gate_verify']
            assert isinstance(bot.AskCodeView(2, 'test'), bot._SafeView)
            assert isinstance(bot.CaptchaModal(2, 'test'), bot._SafeModal)
        finally:
            await instance.close()
    asyncio.run(run())


def test_startup_installs_guard_and_persistent_gate():
    async def run():
        instance = bot.SamBot()
        social_db = sqlite3.connect(':memory:')
        social = bot.Social(instance, social_db, bot.F.services, bot._SafeView, bot._SafeModal)
        with ExitStack() as stack:
            stack.enter_context(patch.object(bot, 'F', social))
            stack.enter_context(patch.object(bot.C, 'GUILD_ID', 0))
            stack.enter_context(patch.object(instance.tree, 'sync', new=AsyncMock()))
            stack.enter_context(patch.object(bot.F, 'register_persistent_views'))
            for name in ('lockdown_watchdog', 'voice_xp_task', 'stats_task', 'auto_slow_task',
                         'stream_watch_task', 'mvp_spotlight_task', 'memory_janitor_task', 'presence_rotator_task'):
                stack.enter_context(patch.object(getattr(bot, name), 'start'))
            try:
                await instance.setup_hook()
                assert instance.get_cog('Verification') is bot._verification_subsystem
                assert instance.get_cog('Panels') is bot._panels_subsystem
                assert instance.get_cog('Rooms') is bot._rooms_subsystem
                assert instance.get_cog('Streamers') is bot._streamers_subsystem
                assert instance.get_cog('Content') is bot._content_subsystem
                assert instance.get_cog('Moderation') is bot._moderation_subsystem
                assert instance.get_cog('Community') is bot._community_subsystem
                assert bot.bot.tree.get_command('invites') is bot.invites_cmd
                assert all(bot.bot.tree.get_command(name) is not None
                           for name in ('lock', 'unlock', 'clear', 'fixperms', 'warn'))
                assert bot.bot.tree.get_command('streamer_audit') is bot.streamer_audit_cmd
                assert bot.bot.tree.get_command('content_preview') is bot.content_preview_cmd
                assert bot.bot.tree.get_command('game_room_recover') is bot.game_room_recover_cmd
                assert all(bot.bot.tree.get_command(name) is not None
                           for name in ('panel_audit', 'panel_recover', 'panel_publish'))
                assert instance.tree.interaction_check is bot._verified_slash_guard
                assert 'gate_verify' in {x.custom_id for v in instance.persistent_views for x in v.children}
                instance.tree.sync.assert_awaited_once()
            finally:
                await commands.Bot.close(instance)
                social_db.close()
    asyncio.run(run())


# إصلاح H4: حالة 'missing-role' اتشالت من بيانات التجاوز — الغياب بقت fail-closed (بتمنع مش بتجازي)
@pytest.mark.parametrize('case', ['dm', 'nonmember', 'bot', 'exempt', 'staff', 'help', 'about', 'verified'])
def test_slash_guard_preserves_existing_bypasses(case):
    async def run():
        role = object()
        i = interaction()
        exempt, level = False, 1
        if case == 'dm':
            i.guild = None
        elif case == 'nonmember':
            i.user = SimpleNamespace(id=2)
        elif case == 'bot':
            i.user.bot = True
        elif case == 'exempt':
            exempt = True
        elif case == 'staff':
            level = 2
        elif case in ('help', 'about'):
            i.command.name = case
        elif case == 'verified':
            i.user.roles = [role]
        with (patch.object(bot, '_is_exempt', return_value=exempt), patch.object(bot, 'staff_level', return_value=level),
              patch.object(bot, 'get_role', return_value=role), patch.object(bot, 'find_text_channel') as find_channel):
            assert await bot._verified_slash_guard(i) is True
            find_channel.assert_not_called()
            i.response.send_message.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize('done,channel_visible', [(False, True), (False, False), (True, True)])
def test_slash_guard_blocks_unverified_and_respects_response_state(done, channel_visible):
    async def run():
        i = interaction(response_done=done)
        channel = SimpleNamespace(mention='<#20>') if channel_visible else None
        with (patch.object(bot, '_is_exempt', return_value=False), patch.object(bot, 'staff_level', return_value=1),
              patch.object(bot, 'get_role', return_value=object()),
              patch.object(bot, 'find_text_channel', return_value=channel)):
            assert await bot._verified_slash_guard(i) is False
        if done:
            i.response.send_message.assert_not_awaited()
        else:
            i.response.send_message.assert_awaited_once()
            args = i.response.send_message.await_args
            assert args.kwargs['ephemeral']
            assert ('<#20>' if channel_visible else bot.C.CH_VERIFY) in args.args[0]
    asyncio.run(run())


def test_slash_guard_remains_blocking_if_response_fails():
    async def run():
        i = interaction()
        i.response.send_message.side_effect = RuntimeError('synthetic')
        with (patch.object(bot, '_is_exempt', return_value=False), patch.object(bot, 'staff_level', return_value=1),
              patch.object(bot, 'get_role', return_value=object()), patch.object(bot, 'find_text_channel', return_value=None)):
            assert await bot._verified_slash_guard(i) is False
    asyncio.run(run())


def test_gate_requires_role_and_skips_already_verified():
    async def run():
        role = object()
        with patch.object(bot, 'get_role', return_value=None):
            i = interaction()
            await button(bot.GateView(), 'تفعيل عضويتي').callback(i)
            assert 'setup' in i.response.send_message.await_args.args[0]
        with patch.object(bot, 'get_role', return_value=role):
            i = interaction(member(roles=[role]))
            await button(bot.GateView(), 'تفعيل عضويتي').callback(i)
            assert 'مفعّلة بالفعل' in i.response.send_message.await_args.args[0]
        assert not bot._CAPTCHA_STATES
    asyncio.run(run())


def test_refresh_invalidates_old_challenge_and_timeout_callback_cannot_expire_new():
    async def run():
        i = interaction()
        _, old = bot._captcha_issue(2, 1, 100)
        view = bot.AskCodeView(2, old)
        with (patch.object(bot.time, 'monotonic', return_value=105),
              patch.object(bot.asyncio, 'to_thread', new=AsyncMock(return_value=io.BytesIO(b'image')))):
            await button(view, 'كود جديد').callback(i)
        state = bot._CAPTCHA_STATES[(1, 2)]
        new = state['challenge_id']
        assert new != old
        bot._captcha_expire(2, 1, old)
        assert 'code' in state
        old_view_click = interaction()
        with patch.object(bot.time, 'monotonic', return_value=106):
            await button(view, 'أنا جاهز').callback(old_view_click)
        assert 'انتهى' in old_view_click.response.send_message.await_args.args[0]
        old_view_click.response.send_modal.assert_not_awaited()
        new_view_click = interaction()
        with patch.object(bot.time, 'monotonic', return_value=106):
            await button(bot.AskCodeView(2, new), 'أنا جاهز').callback(new_view_click)
        assert isinstance(new_view_click.response.send_modal.await_args.args[0], bot.CaptchaModal)
        bot._captcha_expire(2, 1, new)
        assert 'code' not in state
    asyncio.run(run())


def test_captcha_expiry_at_boundary_and_refresh_cooldown():
    async def run():
        _, challenge = bot._captcha_issue(2, 1, 100)
        code = bot._CAPTCHA_STATES[(1, 2)]['code']
        assert bot._captcha_issue(2, 1, 104.99)[0] == 'cooldown'
        assert bot._captcha_check(2, 1, challenge, code, 220) == 'expired'
        expired = interaction()
        with patch.object(bot.time, 'monotonic', return_value=220):
            await button(bot.AskCodeView(2, challenge), 'أنا جاهز').callback(expired)
        assert 'انتهى' in expired.response.send_message.await_args.args[0]
    asyncio.run(run())


def test_refresh_rejects_other_user_through_view_check():
    async def run():
        _, challenge = bot._captcha_issue(2, 1, 100)
        i = interaction(member(3))
        view = bot.AskCodeView(2, challenge)
        with patch.object(bot, '_stale_click', return_value=False):
            assert not await view.interaction_check(i)
        assert "مش ليك" in i.response.send_message.await_args.args[0]
        assert bot._CAPTCHA_STATES[(1, 2)]['challenge_id'] == challenge
    asyncio.run(run())


def test_successful_captcha_records_metric_when_schema_exists_and_fails_open_without_it(tmp_path):
    from pathlib import Path

    async def run():
        role = object()
        for installed in (True, False):
            path = str(tmp_path / f'verification-{installed}.sqlite')
            with sqlite3.connect(path) as conn:
                if installed:
                    conn.executescript(Path('migrations/phase16_operations_and_ticket_feedback.sql').read_text())
                bot._CAPTCHA_STATES.clear()
            _, challenge = bot._captcha_issue(2, 1, 100)
            bot._CAPTCHA_STATES[(1, 2)]['attempts'] = 0
            bot._CAPTCHA_STATES[(1, 2)]['locked'] = False
            actor = member(2)
            guild = SimpleNamespace(id=1, member_count=1, members=[actor])
            modal = bot.CaptchaModal(2, challenge)
            modal.code_input.component._value = bot._CAPTCHA_STATES[(1, 2)]['code']
            i = interaction(actor, guild=guild)
            db = sqlite3.connect(':memory:')
            db.execute('CREATE TABLE xp (guild_id INTEGER,user_id INTEGER,xp INTEGER)')
            try:
                with (patch.object(bot.C, 'DB_FILE', path),
                      patch.object(bot, '_db', db),
                      patch.object(bot.time, 'monotonic', return_value=105),
                      patch.object(bot, 'get_role', return_value=role),
                      patch.object(bot, 'grant_level_roles', new=AsyncMock()),
                      patch.object(bot, 'find_text_channel', return_value=None),
                      patch.object(bot, 'reply_with_asset', new=AsyncMock()) as reply):
                    await modal.on_submit(i)
                actor.add_roles.assert_awaited_once_with(role, reason='كابتشا ناجح')
                reply.assert_awaited_once()
                i.followup.send.assert_awaited_once()
                with sqlite3.connect(path) as conn:
                    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                          "AND name='verification_events'").fetchone()
                    if installed:
                        assert exists and conn.execute(
                            'SELECT guild_id,user_id FROM verification_events').fetchone() == (1, 2)
                    else:
                        assert exists is None
            finally:
                db.close()
    asyncio.run(run())


def test_gate_issues_private_challenge_and_respects_cooldown():
    async def run():
        i = interaction()
        with (patch.object(bot, 'get_role', return_value=object()),
              patch.object(bot.time, 'monotonic', return_value=100),
              patch.object(bot.asyncio, 'to_thread', new=AsyncMock(return_value=io.BytesIO(b'image')))):
            await button(bot.GateView(), 'تفعيل عضويتي').callback(i)
            i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            payload = i.followup.send.await_args.kwargs
            assert payload['ephemeral'] and isinstance(payload['view'], bot.AskCodeView)
            assert not payload['allowed_mentions'].users
            again = interaction()
            await button(bot.GateView(), 'تفعيل عضويتي').callback(again)
            assert 'استنى 5 ثواني' in again.response.send_message.await_args.args[0]
    asyncio.run(run())


def test_missing_guild_or_nonmember_gate_is_rejected():
    async def run():
        for no_guild in (True, False):
            i = interaction()
            if no_guild:
                i.guild = None
            else:
                i.user = SimpleNamespace(id=2)
            with patch.object(bot, 'get_role') as get_role:
                await button(bot.GateView(), 'تفعيل عضويتي').callback(i)
                get_role.assert_not_called()
                assert 'للسيرفرات فقط' in i.response.send_message.await_args.args[0]
        assert not bot._CAPTCHA_STATES
    asyncio.run(run())


def test_captcha_image_failure_is_private_and_challenge_expires():
    async def run():
        i = interaction()
        with (patch.object(bot.time, 'monotonic', return_value=100),
              patch.object(bot.asyncio, 'to_thread', new=AsyncMock(side_effect=OSError('synthetic')))):
            await bot._captcha_send(i)
        assert 'الصورة مش جاهزة' in i.followup.send.await_args.args[0]
        assert i.followup.send.await_args.kwargs['ephemeral']
        state = bot._CAPTCHA_STATES[(1, 2)]
        assert bot._captcha_check(2, 1, state['challenge_id'], state['code'], 220) == 'expired'
    asyncio.run(run())
