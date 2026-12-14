"""Focused regression tests for the F-batch moderation/verification fixes.

كل اختبار هنا بيغطي إصلاح محدد من تقرير التدقيق:
H4/H5 (verification) — M1/M2/M4/M5/M6/M8 (moderation) باستخدام Discord doubles فقط.
"""
import asyncio
import logging
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot
import runtime_cache


# ══════════════════════ إصلاح H4: الحرس fail-closed ══════════════════════

def _member_like(uid=2):
    actor = MagicMock(spec=discord.Member)
    actor.id = uid
    actor.bot = False
    return actor


def _guard_interaction():
    return SimpleNamespace(
        guild=SimpleNamespace(id=1), user=_member_like(),
        command=SimpleNamespace(name='profile'),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()))


def test_slash_guard_fails_closed_when_verified_role_missing(caplog):
    """رتبة Verified ناقصة/مش قابلة للحل = منع كل الأوامر + تحذير في اللوج، مش فتح للكل."""
    async def run():
        i = _guard_interaction()
        with (patch.object(bot, '_is_exempt', return_value=False),
              patch.object(bot, 'staff_level', return_value=1),
              patch.object(bot, 'get_role', return_value=None)):
            with caplog.at_level(logging.WARNING, logger='cogs.verification'):
                assert await bot._verified_slash_guard(i) is False
            i.response.send_message.assert_not_awaited()
            i.followup.send.assert_not_awaited()
        assert any('fail-closed' in r.message for r in caplog.records)
    asyncio.run(run())


def test_slash_guard_still_passes_verified_member_when_role_exists():
    """الرتبة موجودة والعضو موثّق = مرور عادي (مفيش تغيير في السلوك الصحيح)."""
    async def run():
        i = _guard_interaction()
        role = object()
        i.user.roles = [role]
        with (patch.object(bot, '_is_exempt', return_value=False),
              patch.object(bot, 'staff_level', return_value=1),
              patch.object(bot, 'get_role', return_value=role)):
            assert await bot._verified_slash_guard(i) is True
    asyncio.run(run())


# ══════════════════════ إصلاح H5: الكابتشا ══════════════════════

def test_captcha_reissue_does_not_reset_failure_counter():
    bot._CAPTCHA_STATES.clear()
    try:
        _, challenge = bot._captcha_issue(2, 1, 100)
        assert bot._captcha_check(2, 1, challenge, "00000", 101) == 'wrong'
        status, challenge = bot._captcha_issue(2, 1, 106)
        assert status == 'ok'
        assert bot._CAPTCHA_STATES[(1, 2)]['failures'] == 1
        assert bot._captcha_check(2, 1, challenge, "00000", 107) == 'wrong'
        status, challenge = bot._captcha_issue(2, 1, 112)
        assert status == 'ok'
        assert bot._captcha_check(2, 1, challenge, "00000", 113) == 'timeout'
        assert bot._captcha_issue(2, 1, 119) == ('locked', None)
        assert bot._captcha_issue(2, 1, 714)[0] == 'ok'
    finally:
        bot._CAPTCHA_STATES.clear()


def test_captcha_full_table_evicts_oldest_and_still_issues_code():
    """جدول كامل = طرد أقدم حالة وإصدار الكود عادي — مش رفض العضو برسالة busy."""
    bot._CAPTCHA_STATES.clear()
    # [إصلاح البند 18] عزل حصار الكابتشا المحفوظ في guild_cfg (قاموس محلي)
    # كي لا يتسرب الحصار المسجّل بين اختبارات الموديول.
    _store = {}
    try:
        with (patch.object(bot, 'get_cfg', side_effect=lambda gid: _store.setdefault(gid, {})),
              patch.object(bot, 'cfg_update',
                           side_effect=lambda gid, fn: (fn(_store.setdefault(gid, {})),
                                                        _store.setdefault(gid, {}))[1])):
            max_states = bot._verification_subsystem.components._CAPTCHA_MAX_STATES
            # املا الجدول بالكامل بحالات لسه معايا مهلة (عشان التنظيف التلقائي ما يمسحهاش)
            for idx in range(max_states):
                bot._CAPTCHA_STATES[(1000, idx)] = {
                    'failures': 0, 'locked_until': 0.0,
                    'retain_until': 1e12, 'issued_at': 0.0}
            oldest_key = next(iter(bot._CAPTCHA_STATES))
            status, challenge = bot._captcha_issue(42, 7, 100)
            assert status == 'ok'
            assert len(bot._CAPTCHA_STATES) == max_states          # الحجم محدود دايمًا
            assert oldest_key not in bot._CAPTCHA_STATES           # الأقدم إدراجًا اتطرد
            assert (7, 42) in bot._CAPTCHA_STATES
            assert bot._CAPTCHA_STATES[(7, 42)]['challenge_id'] == challenge
    finally:
        bot._CAPTCHA_STATES.clear()


# ══════════════════════ إصلاح M2: قفل الطوارئ المشترك ══════════════════════

def test_touch_lockdown_serializes_through_the_lockdown_lock():
    """_touch_lockdown بتستنى نفس قفل start/end — مش read-modify-write متسابق."""
    async def run():
        locks = {}
        store = {4: {'lockdown': {'active': True, 'last_activity': 0.0}}}
        order = []
        lock = runtime_cache.get_or_create_lock(locks, 4, max_entries=128)

        async def holder():
            async with lock:
                order.append('held')
                await asyncio.sleep(0.01)
                order.append('released')

        async def touch():
            await bot._touch_lockdown(4)
            order.append('touched')

        with (patch.object(bot, '_LOCKDOWN_LOCKS', locks),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: store[gid]),
              patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(store[gid]))):
            task = asyncio.create_task(holder())
            await asyncio.sleep(0.001)
            await touch()
            await task
        assert order == ['held', 'released', 'touched']   # التاتش استنى القفل
        assert store[4]['lockdown']['last_activity'] > 0
    asyncio.run(run())


def test_touch_lockdown_ignores_inactive_lockdown():
    async def run():
        store = {4: {}}
        with (patch.object(bot, '_LOCKDOWN_LOCKS', {}),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: store[gid]),
              patch.object(bot, 'cfg_update') as save):
            await bot._touch_lockdown(4)
            save.assert_not_called()    # مفيش طوارئ = مفيش كتابة cfg
    asyncio.run(run())


# ══════════════════════ إصلاح M1: سنابشوت قبل التعديل + فشل الاسترجاع ══════════════════════

def _lockdown_guild(channels):
    """سيرفر اصطناعي بقسم عام واحد وفيه الرومات المعطاة."""
    cat = SimpleNamespace(name=bot.C.CAT_GENERAL, channels=channels)
    guild = SimpleNamespace(id=9, categories=[cat],
                            default_role=MagicMock(id=1, name='@everyone'))
    guild.get_channel = lambda cid: next((c for c in channels if c.id == cid), None)
    return guild


def _text_channel(ch_id, name='general-chat'):
    ch = MagicMock(spec=discord.TextChannel)
    ch.id, ch.name = ch_id, name
    ch.overwrites = {}
    ch.overwrites_for = lambda target: discord.PermissionOverwrite()
    ch.edit = AsyncMock()
    return ch


def test_lockdown_persists_snapshot_before_any_channel_edit():
    async def run():
        ch = _text_channel(77)
        guild = _lockdown_guild([ch])
        store = {9: {}}
        events = []

        def fake_save(gid, data):
            events.append(('save', bool(data.get('lockdown', {}).get('saved'))))

        def fake_edit(**kw):
            events.append('edit')

        ch.edit = AsyncMock(side_effect=fake_edit)
        with (patch.object(bot, '_LOCKDOWN_LOCKS', {}),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: store[gid]),
              patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: (fn(store[gid]), fake_save(gid, store[gid]))),
              patch.object(bot, 'get_role', return_value=None),
              patch.object(bot, 'find_text_channel', return_value=None)):
            await bot._start_lockdown_inner(guild, 'manual', 'اختبار')
        # أول كتابة للحالة كانت فيها السنابشوت كامل وقبل أي تعديل روم
        assert events[0] == ('save', True)
        assert all(e != 'edit' for e in events[:1])
        ld = store[9]['lockdown']
        assert ld['active'] is True
        assert '77' in ld['saved'] and 'everyone' in ld['saved']['77']
        assert ld['locked'] == [77]            # اتحدّث بعد نجاح التعديل
        assert ch.edit.await_count == 1
    asyncio.run(run())


def test_lockdown_release_failure_keeps_state_and_reports_channels():
    async def run():
        ch = _text_channel(77)
        guild = _lockdown_guild([ch])
        store = {9: {'lockdown': {
            'active': True, 'kind': 'manual', 'started': 1.0, 'last_activity': 1.0,
            'locked': [77],
            'saved': {'77': {'everyone': {'allow': 1024, 'deny': 0},
                             'verified': {'allow': 0, 'deny': 2048}}},
        }}}
        ch.edit.side_effect = RuntimeError('discord unavailable')
        vr = MagicMock(id=55, name=bot.C.VERIFIED_ROLE)
        with (patch.object(bot, '_LOCKDOWN_LOCKS', {}),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: store[gid]),
              patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(store[gid])),
              patch.object(bot, 'get_role', side_effect=lambda g, n: vr),
              patch.object(bot, 'log_action', new=AsyncMock()) as la):
            status = await bot._end_lockdown_inner(guild, 'admin')
            assert status == 'partial'
            ld = store[9]['lockdown']
            # الحالة ما اتصفّرتش — عشان الروم ما تفضلش مقفولة بلا سجل استرجاع
            assert ld['active'] is True
            assert ld['locked'] == [77]
            assert ld['release_review_required'] is True
            assert ch.edit.await_count == 1
            assert await bot._end_lockdown_inner(guild, 'watchdog', manual=False) == 'partial'
            assert ch.edit.await_count == 1
            assert 'استرجاع ناقص' in la.await_args.args[1]
            assert '<#77>' in la.await_args.args[2]
    asyncio.run(run())


def test_lockdown_release_success_clears_state_and_restores_snapshot():
    async def run():
        ch = _text_channel(77)
        guild = _lockdown_guild([ch])
        store = {9: {'lockdown': {
            'active': True, 'kind': 'manual', 'started': 1.0, 'last_activity': 1.0,
            'locked': [77],
            'saved': {'77': {'everyone': {'allow': 1024, 'deny': 2048}}},
        }}}
        vr = MagicMock(id=55, name=bot.C.VERIFIED_ROLE)
        with (patch.object(bot, '_LOCKDOWN_LOCKS', {}),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: store[gid]),
              patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(store[gid])),
              patch.object(bot, 'get_role', side_effect=lambda g, n: vr),
              patch.object(bot, 'log_action', new=AsyncMock())):
            status = await bot._end_lockdown_inner(guild, 'admin')
            assert status == 'ok'
            ld = store[9]['lockdown']
            assert ld['active'] is False and ld['saved'] == {} and ld['locked'] == []
            ows = ch.edit.await_args.kwargs['overwrites']
            assert ows[guild.default_role].send_messages is False   # رجعت بالسنابشوت (deny 2048)
    asyncio.run(run())


# ══════════════════════ إصلاح M3: الاسترجاع من السنابشوت مش القوالب ══════════════════════

def test_clan_channel_release_uses_saved_overwrites_not_template():
    async def run():
        ch = _text_channel(88, name=bot.C.CH_CLAN_CHAT)
        guild = _lockdown_guild([ch])
        store = {9: {'lockdown': {
            'active': True, 'kind': 'manual', 'started': 1.0, 'last_activity': 1.0,
            'locked': [88],
            'saved': {'88': {'everyone': {'allow': 0, 'deny': 0},
                             'verified': {'allow': 1024 + 32768, 'deny': 0}}},
        }}}
        vr = MagicMock(id=55, name=bot.C.VERIFIED_ROLE)
        with (patch.object(bot, '_LOCKDOWN_LOCKS', {}),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: store[gid]),
              patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(store[gid])),
              patch.object(bot, 'get_role', side_effect=lambda g, n: vr),
              patch.object(bot, 'log_action', new=AsyncMock())):
            status = await bot._end_lockdown_inner(guild, 'admin')
            assert status == 'ok'
            ows = ch.edit.await_args.kwargs['overwrites']
            # القالب (clan_chat_ows) كان هيحط view_channel=False على @everyone —
            # السنابشوت بيرجّع الحالة الأصلية: مفيش overwrite على everyone أصلًا.
            assert guild.default_role not in ows
            # ورتبة الموثّق رجعت بـ pair محفوظ (view + attach) مش قالب الميديا
            assert ows[vr].view_channel is True and ows[vr].attach_files is True
    asyncio.run(run())


# ══════════════════════ إصلاح M4: الفورم والستيج بيتقفلوا ══════════════════════

def test_lockdown_includes_forum_and_stage_channels():
    async def run():
        forum = MagicMock(spec=discord.ForumChannel)
        forum.id, forum.name = 11, 'forum-hall'
        forum.overwrites = {}
        forum.overwrites_for = lambda target: discord.PermissionOverwrite()
        forum.edit = AsyncMock()
        stage = MagicMock(spec=discord.StageChannel)
        stage.id, stage.name = 12, 'stage-hall'
        stage.overwrites = {}
        stage.overwrites_for = lambda target: discord.PermissionOverwrite()
        stage.edit = AsyncMock()
        guild = _lockdown_guild([forum, stage])
        everyone = guild.default_role
        store = {9: {}}
        with (patch.object(bot, '_LOCKDOWN_LOCKS', {}),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: store[gid]),
              patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(store[gid])),
              patch.object(bot, 'get_role', return_value=None),
              patch.object(bot, 'find_text_channel', return_value=None)):
            await bot._start_lockdown_inner(guild, 'manual', 'اختبار')
        assert store[9]['lockdown']['locked'] == [11, 12]
        forum_ows = forum.edit.await_args.kwargs['overwrites']
        stage_ows = stage.edit.await_args.kwargs['overwrites']
        # الفورم بيتقفل بنشر البوستات، والستيج بالدخول + الكلام معًا
        assert forum_ows[everyone].send_messages is False
        assert stage_ows[everyone].connect is False
        assert stage_ows[everyone].send_messages is False
    asyncio.run(run())


def test_release_restores_forum_and_stage_from_snapshot():
    async def run():
        forum = MagicMock(spec=discord.ForumChannel)
        forum.id, forum.name = 11, 'forum-hall'
        forum.overwrites = {}
        forum.overwrites_for = lambda target: discord.PermissionOverwrite()
        forum.edit = AsyncMock()
        stage = MagicMock(spec=discord.StageChannel)
        stage.id, stage.name = 12, 'stage-hall'
        stage.overwrites = {}
        stage.overwrites_for = lambda target: discord.PermissionOverwrite()
        stage.edit = AsyncMock()
        guild = _lockdown_guild([forum, stage])
        everyone = guild.default_role
        store = {9: {'lockdown': {
            'active': True, 'kind': 'manual', 'started': 1.0, 'last_activity': 1.0,
            'locked': [11, 12],
            'saved': {'11': {'everyone': {'allow': 0, 'deny': 0}},
                      '12': {'everyone': {'allow': 1024, 'deny': 0}}},
        }}}
        with (patch.object(bot, '_LOCKDOWN_LOCKS', {}),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: store[gid]),
              patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(store[gid])),
              patch.object(bot, 'get_role', return_value=None),
              patch.object(bot, 'log_action', new=AsyncMock())):
            status = await bot._end_lockdown_inner(guild, 'admin')
            assert status == 'ok'
            assert everyone not in forum.edit.await_args.kwargs['overwrites']
            restored_stage = stage.edit.await_args.kwargs['overwrites']
            assert restored_stage[everyone].view_channel is True
            assert restored_stage[everyone].connect is None      # القفل اترفع مش None خالص
    asyncio.run(run())


# ══════════════════════ إصلاح M5: المصيدة ══════════════════════

def test_trap_alerts_have_per_member_cooldown_and_honest_logging():
    async def run():
        comps = bot._moderation_subsystem.components
        comps._TRAP_ALERTS.clear()
        guild = SimpleNamespace(id=3)
        member = SimpleNamespace(id=5, name='trap-flooder', mention='<@5>',
                                 edit=AsyncMock(), send=AsyncMock(), bot=False)
        message = SimpleNamespace(guild=guild, delete=AsyncMock(),
                                  channel=SimpleNamespace(name=bot.C.CH_TRAP))
        log_ch = SimpleNamespace(send=AsyncMock())
        try:
            with (patch.object(bot, '_is_exempt', return_value=False),
                  patch.object(bot, 'staff_level', return_value=0),
                  patch.object(bot, 'log_channel', new=AsyncMock(return_value=log_ch)),
                  patch.object(bot, 'log_action', new=AsyncMock()) as la):
                assert await bot.handle_trap(message, member) is True
                assert await bot.handle_trap(message, member) is True
                assert member.edit.await_count == 2     # التايم آوت بيتطبق كل مرة
                assert member.send.await_count == 1     # الخاص مرة واحدة في المهلة
                assert log_ch.send.await_count == 1     # التنبيه مرة واحدة في المهلة
                embed = log_ch.send.await_args.kwargs['embed']
                assert 'تايم آوت' in embed.description and 'ينتهي' in embed.description
                assert 'مراجعة يدوية' not in embed.description
                assert 'اتايم-آوت' in la.await_args.args[2]   # وصف log_action (args[2])
                # بعد انتهاء المهلة: فشل التايم آوت بيتسجل بصراحة — مش نجاح مزيّف
                key = (3, 5)
                comps._TRAP_ALERTS[key] -= comps._TRAP_ALERT_COOLDOWN_SEC + 1
                member.edit.reset_mock()
                member.edit.side_effect = RuntimeError('discord unavailable')
                assert await bot.handle_trap(message, member) is True
                assert member.send.await_count == 2
                assert 'مراجعة يدوية' in la.await_args.args[2]
                failure_embed = log_ch.send.await_args_list[-1].kwargs['embed']
                assert 'مراجعة يدوية' in failure_embed.description
                assert 'ينتهي' not in failure_embed.description   # مفيش توقيت نهاية وهمي
        finally:
            comps._TRAP_ALERTS.clear()
    asyncio.run(run())


def test_trap_view_prefers_stored_target_and_last_id_fallback():
    """الـ target_id المتخزن في الـ view هو المرجع — والاحتياطي بياخد آخر id مش أول واحد."""
    stored = bot.TrapAlertView(42)
    assert stored._resolve(SimpleNamespace(message=SimpleNamespace(embeds=[]))) == 42
    view = bot.TrapAlertView()
    # اسم العضو المنتحل بيجي قبل الـ id الحقيقي — الأخير هو اللي بيتحط في الأزرار
    msg = SimpleNamespace(embeds=[discord.Embed(description='**id:111 impersonator** | id:777')])
    assert view._resolve(SimpleNamespace(message=msg)) == 777
    assert view._resolve(SimpleNamespace(message=SimpleNamespace(embeds=[discord.Embed()]))) == 0


# ══════════════════════ إصلاح M6: جدران النص المتدرجة + الحد الأقصى للمسح ══════════════════════

def test_wall_of_text_escalates_with_shared_strikes():
    async def run():
        # check_same_thread=False يعكس اتصال الإنتاج (SharedConnection) —
        # تسجيل المخالفة يُنفّذ عبر asyncio.to_thread خارج حلقة الأحداث.
        db = sqlite3.connect(':memory:', check_same_thread=False)
        db.execute('CREATE TABLE profanity_strikes (guild_id INTEGER, user_id INTEGER, '
                   'strikes INTEGER, last_offense REAL, PRIMARY KEY(guild_id, user_id))')
        guild = SimpleNamespace(id=5)
        member = SimpleNamespace(id=9, mention='<@9>', edit=AsyncMock(), bot=False)
        channel = SimpleNamespace(send=AsyncMock())
        content = "سطر\n" * bot.C.SPAM_MAX_LINES
        message = SimpleNamespace(guild=guild, channel=channel, content=content, delete=AsyncMock())
        try:
            with (patch.object(bot, '_db', db),
                  patch.object(bot, '_is_exempt', return_value=False),
                  patch.object(bot, 'staff_level', return_value=0),
                  patch.object(bot, 'log_action', new=AsyncMock())):
                assert await bot.handle_spam(message, member) is True
                member.edit.assert_not_awaited()      # أول مخالفة: مسح + تحذير بس
                assert await bot.handle_spam(message, member) is True
                first_until = member.edit.await_args.kwargs['timed_out_until']
                first_delta = (first_until - discord.utils.utcnow()).total_seconds()
                assert 59 * 60 < first_delta <= 61 * 60        # المخالفة الثانية: كتم ساعة
                member.edit.reset_mock()
                assert await bot.handle_spam(message, member) is True
                second_delta = (member.edit.await_args.kwargs['timed_out_until']
                                - discord.utils.utcnow()).total_seconds()
                assert 23 * 3600 < second_delta <= 25 * 3600   # المخالفة الثالثة: يوم كامل
        finally:
            db.close()
    asyncio.run(run())


def test_spam_purge_limit_is_bounded_100():
    async def run():
        guild = SimpleNamespace(id=6, ban=AsyncMock())
        channel = SimpleNamespace(id=7, purge=AsyncMock(return_value=[]), send=AsyncMock())
        message = SimpleNamespace(guild=guild, channel=channel,
                                  content='<@1> <@2> <@3> <@4>', mentions=[],
                                  role_mentions=[], mention_everyone=False,
                                  id=8, delete=AsyncMock())
        member = SimpleNamespace(id=10, mention='<@10>', edit=AsyncMock(),
                                 send=AsyncMock(), bot=False)
        with (patch.object(bot, 'SPAM_BUF', {}), patch.object(bot, '_CROSS_CH_SPAM', {}),
              patch.object(bot, '_record_profanity_strike', new=AsyncMock(return_value=1)), patch.object(bot, 'LOCKDOWN_ATTACKERS', {}),
              patch.object(bot, '_is_exempt', return_value=False),
              patch.object(bot, 'staff_level', return_value=0),
              patch.object(bot, '_touch_lockdown', new=AsyncMock()),
              patch.object(bot, 'log_action', new=AsyncMock()),
              patch.object(bot, 'start_lockdown', new=AsyncMock())):
            assert await bot.handle_spam(message, member) is True
            assert channel.purge.await_args.kwargs['limit'] == 100
    asyncio.run(run())


# ══════════════════════ إصلاح M8: فك القفل اليدوي متماثل ══════════════════════

def test_unlock_restores_saved_overwrites_symmetrically():
    async def run():
        everyone = MagicMock(id=1, name='@everyone', position=0)
        everyone.is_default.return_value = True
        mod_role = MagicMock(id=2, name='Mods', position=30)
        mod_role.is_default.return_value = False
        plain_role = MagicMock(id=3, name='Plain', position=2)
        plain_role.is_default.return_value = False
        guild = SimpleNamespace(id=1, default_role=everyone,
                                roles=[everyone, mod_role, plain_role])
        guild.get_role = lambda rid: {1: everyone, 2: mod_role, 3: plain_role}.get(rid)
        ch = MagicMock(spec=discord.TextChannel)
        ch.id, ch.name, ch.mention = 5, 'synthetic-chat', '#synthetic'
        ch.edit = AsyncMock()
        ch.set_permissions = AsyncMock()
        # رتبة الإشراف كان ليها overwrite مخصوص (إدارة رسايل + كتابة) قبل القفل
        ch.overwrites = {mod_role: discord.PermissionOverwrite(manage_messages=True,
                                                              send_messages=True)}
        def _ow_for(target):
            out = discord.PermissionOverwrite()
            for k, v in (ch.overwrites.get(target) or ()):
                setattr(out, k, v)
            return out
        ch.overwrites_for = _ow_for
        state = {'touched': [1, 2, 3],
                 'overwrites': {'2': {'allow': discord.Permissions(
                     manage_messages=True, send_messages=True).value, 'deny': 0}}}
        cfg_store = {1: {'channel_locks': {'5': state}}}
        i = SimpleNamespace(guild=guild, user=SimpleNamespace(mention='staff'), channel=ch,
                            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                            followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot, 'get_cfg', side_effect=lambda gid: cfg_store[gid]),
              patch.object(bot, 'cfg_update',
                           side_effect=lambda gid, fn: fn(cfg_store[gid])),
              patch.object(bot, 'get_role', return_value=None),
              patch.object(bot, 'log_action', new=AsyncMock())):
            await bot.unlock_cmd.callback(i)
            restored = ch.edit.await_args.kwargs['overwrites']
            # الرتبة اللي كانت ليها صلاحيات رجعت بيها بالكامل (مش None واضح الأصلية)
            assert restored[mod_role] == discord.PermissionOverwrite(
                manage_messages=True, send_messages=True)
            # everyone كانت بتورث من القسم → overwrite القفل اتشال خالص
            assert everyone not in restored
            # الرتبة اللي القفل هو اللي ضافها من غير حالة سابقة → اتشالت كمان
            assert plain_role not in restored
            assert cfg_store[1]['channel_locks'] == {}
            assert 'اتفتح' in i.followup.send.await_args.args[0]
    asyncio.run(run())


def test_unlock_without_saved_state_falls_back_to_legacy_behavior():
    async def run():
        everyone = MagicMock(id=1, name='@everyone')
        guild = SimpleNamespace(id=2, default_role=everyone, roles=[])
        ch = MagicMock(spec=discord.TextChannel)
        ch.id, ch.name, ch.mention = 6, 'legacy-chat', '#legacy'
        ch.set_permissions = AsyncMock()
        cfg_store = {2: {}}
        i = SimpleNamespace(guild=guild, user=SimpleNamespace(mention='staff'), channel=ch,
                            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                            followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot, 'get_cfg', side_effect=lambda gid: cfg_store[gid]),
              patch.object(bot, 'get_role', return_value=None),
              patch.object(bot, 'log_action', new=AsyncMock())):
            await bot.unlock_cmd.callback(i)
            # قفل قديم من نسخة قبل الإصلاح: سلوك everyone بس بـ None (Verified مش موجودة)
            call = ch.set_permissions.await_args
            assert call.args[0] is everyone and call.kwargs['send_messages'] is None
            assert call.kwargs['reason'].startswith('unlock by')
            ch.edit.assert_not_awaited()
    asyncio.run(run())


def test_lockdown_release_missing_cache_preserves_snapshot():
    async def run():
        guild = _lockdown_guild([])
        store = {9: {'lockdown': {'active': True, 'locked': [77],
                  'saved': {'77': {'everyone': {'allow': 1024, 'deny': 0}}}}}}
        with (patch.object(bot, '_LOCKDOWN_LOCKS', {}),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: store[gid]),
              patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(store[gid])),
              patch.object(bot, 'get_role', return_value=None),
              patch.object(bot, 'log_action', new=AsyncMock())):
            status = await bot._end_lockdown_inner(guild, 'admin')
        assert status == 'partial'
        assert store[9]['lockdown']['active'] is True
        assert '77' in store[9]['lockdown']['saved']
    asyncio.run(run())


def test_lockdown_partial_failures_are_reported_and_alert_is_not_retried():
    async def run():
        first, second = _text_channel(77), _text_channel(78)
        second.edit.side_effect = OSError('response lost')
        guild = _lockdown_guild([first, second])
        store = {9: {}}
        alert = SimpleNamespace(send=AsyncMock(side_effect=OSError('uncertain alert')))
        with (patch.object(bot, '_LOCKDOWN_LOCKS', {}),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: store[gid]),
              patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(store[gid])),
              patch.object(bot, 'get_role', return_value=None),
              patch.object(bot, '_trusted_staff_role', return_value=None),
              patch.object(bot, 'find_text_channel', side_effect=lambda g, name: alert if name == bot.C.CH_ADMIN else None)):
            result = await bot._start_lockdown_inner(guild, 'manual', 'test')
        assert result == 'partial'
        assert store[9]['lockdown']['locked'] == [77]
        alert.send.assert_awaited_once()
        assert 'partial' in alert.send.await_args.kwargs['embed'].description
    asyncio.run(run())


@pytest.mark.parametrize(('status', 'expected'), [('ok', 'تم تطبيق'), ('partial', 'جزئي'),
                                                 ('already', 'بالفعل'), (None, 'غير مؤكد')])
def test_raidmode_response_reflects_lockdown_outcome(status, expected):
    async def run():
        i = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(mention='staff'),
                            response=SimpleNamespace(defer=AsyncMock()),
                            followup=SimpleNamespace(send=AsyncMock()))
        with patch.object(bot, 'start_lockdown', new=AsyncMock(return_value=status)):
            await bot.raidmode_cmd.callback(i, SimpleNamespace(value='on'))
        assert expected in i.followup.send.await_args.args[0]
    asyncio.run(run())


def test_lockdown_touch_rechecks_state_and_preserves_newer_config():
    async def run():
        stale = {'lockdown': {'active': True, 'last_activity': 1}}
        current = {'lockdown': {'active': False}, 'channel_locks': {'5': {'phase': 'applying'}}}
        with (patch.object(bot, '_LOCKDOWN_LOCKS', {}),
              patch.object(bot, 'get_cfg', return_value=stale),
              patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(current)),
              patch.object(bot, 'save_cfg', side_effect=AssertionError('stale full write'))):
            await bot._touch_lockdown(4)
        assert current == {'lockdown': {'active': False}, 'channel_locks': {'5': {'phase': 'applying'}}}
    asyncio.run(run())


def test_watchdog_skips_lockdowns_flagged_for_release_review():
    async def run():
        guilds = [SimpleNamespace(id=7), SimpleNamespace(id=8)]
        configs = {7: {'lockdown': {'active': True, 'last_activity': 0,
                                    'release_review_required': True}},
                   8: {'lockdown': {'active': True, 'last_activity': 0}}}
        fake_bot = SimpleNamespace(guilds=guilds)
        with (patch.object(bot, 'bot', fake_bot),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: configs[gid]),
              patch.object(bot, 'end_lockdown', new=AsyncMock()) as end):
            await bot.lockdown_watchdog.coro()
        end.assert_awaited_once_with(guilds[1], 'المراقب الزمني', manual=False)
    asyncio.run(run())


def test_lockdown_release_marks_review_before_discord_and_preserves_other_config(tmp_path):
    async def run():
        from db import connection, config_store
        db = connection.open_shared(str(tmp_path / 'guild.sqlite'))
        db.execute('CREATE TABLE guild_cfg (guild_id INTEGER PRIMARY KEY, data TEXT NOT NULL)')
        db.commit()
        ch = _text_channel(77)
        guild = _lockdown_guild([ch])
        config_store.save(db, 9, {'lockdown': {'active': True, 'kind': 'manual', 'started': 1,
            'locked': [77], 'saved': {'77': {'everyone': {'allow': 1024, 'deny': 0}}}}})
        async def interrupted(**kwargs):
            assert config_store.get(db, 9)['lockdown']['release_review_required'] is True
            config_store.cfg_update(db, 9, lambda cfg: cfg.update({'channel_locks': {'5': {'phase': 'applying'}}}))
            raise asyncio.CancelledError()
        ch.edit.side_effect = interrupted
        try:
            with (patch.object(bot, '_db', db), patch.object(bot, 'get_role', return_value=None)):
                with pytest.raises(asyncio.CancelledError):
                    await bot._end_lockdown_inner(guild, 'admin')
                state = bot.get_cfg(9)
                assert state['lockdown']['release_review_required'] is True
                assert state['channel_locks']['5']['phase'] == 'applying'
                assert await bot._end_lockdown_inner(guild, 'watchdog', manual=False) == 'partial'
                ch.edit.assert_awaited_once()
        finally:
            db.close()
    asyncio.run(run())


def test_lockdown_release_does_not_clear_a_changed_snapshot(tmp_path):
    async def run():
        from db import connection, config_store
        db = connection.open_shared(str(tmp_path / 'guild.sqlite'))
        db.execute('CREATE TABLE guild_cfg (guild_id INTEGER PRIMARY KEY, data TEXT NOT NULL)')
        db.commit()
        ch = _text_channel(77)
        guild = _lockdown_guild([ch])
        config_store.save(db, 9, {'lockdown': {'active': True, 'started': 1, 'locked': [77],
            'saved': {'77': {'everyone': {'allow': 1024, 'deny': 0}}}}})
        async def edit_and_change(**kwargs):
            config_store.cfg_update(db, 9, lambda cfg: cfg['lockdown'].update({'last_activity': 99}))
        ch.edit.side_effect = edit_and_change
        try:
            with (patch.object(bot, '_db', db), patch.object(bot, 'get_role', return_value=None),
                  patch.object(bot, 'log_action', new=AsyncMock()) as log_action):
                assert await bot._end_lockdown_inner(guild, 'admin') == 'partial'
                state = bot.get_cfg(9)['lockdown']
                assert state['active'] is True and state['release_review_required'] is True
                assert state['last_activity'] == 99
                log_action.assert_not_awaited()
        finally:
            db.close()
    asyncio.run(run())


def test_lockdown_reservation_does_not_replace_concurrent_active_snapshot():
    async def run():
        ch = _text_channel(77)
        guild = _lockdown_guild([ch])
        existing = {'active': True, 'saved': {'99': {'everyone': {'allow': 1, 'deny': 0}}}}
        store = {9: {'lockdown': existing}}
        with (patch.object(bot, 'get_cfg', return_value={}),
              patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(store[gid])),
              patch.object(bot, 'get_role', return_value=None),
              patch.object(bot, 'find_text_channel', return_value=None)):
            assert await bot._start_lockdown_inner(guild, 'manual', 'test') == 'already'
        assert store[9]['lockdown'] is existing
        ch.edit.assert_not_awaited()
    asyncio.run(run())


def test_watchdog_rechecks_quiet_period_after_acquiring_lock():
    async def run():
        ch = _text_channel(77)
        guild = _lockdown_guild([ch])
        state = {'active': True, 'last_activity': bot.time.time(), 'locked': [77],
                 'saved': {'77': {'everyone': {'allow': 0, 'deny': 0}}}}
        with (patch.object(bot, 'get_cfg', return_value={'lockdown': state}),
              patch.object(bot, 'cfg_update', side_effect=AssertionError('unexpected write'))):
            assert await bot._end_lockdown_inner(guild, 'watchdog', manual=False) == 'partial'
        ch.edit.assert_not_awaited()
    asyncio.run(run())


def test_manual_retry_only_restores_previously_failed_channels():
    async def run():
        first, second = _text_channel(77), _text_channel(78)
        second.edit.side_effect = OSError('response lost')
        guild = _lockdown_guild([first, second])
        snapshot = {'everyone': {'allow': 1024, 'deny': 0}}
        store = {9: {'lockdown': {'active': True, 'locked': [77, 78],
                    'saved': {'77': snapshot, '78': snapshot}}}}
        with (patch.object(bot, 'get_cfg', side_effect=lambda gid: store[gid]),
              patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(store[gid])),
              patch.object(bot, 'get_role', return_value=None),
              patch.object(bot, 'log_action', new=AsyncMock())):
            assert await bot._end_lockdown_inner(guild, 'admin') == 'partial'
            assert store[9]['lockdown']['release_failed_only'] is True
            second.edit.side_effect = None
            assert await bot._end_lockdown_inner(guild, 'admin') == 'ok'
        first.edit.assert_awaited_once()
        assert second.edit.await_count == 2
    asyncio.run(run())
