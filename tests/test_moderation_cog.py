"""Moderation extraction tests using only synthetic Discord doubles."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

import bot


def interaction(guild=None, user=None, channel=None, message=None):
    return SimpleNamespace(guild=guild, user=user, channel=channel, message=message,
                           response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


def test_cog_registration_and_persistent_ids():
    async def run():
        instance = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        try:
            await instance.add_cog(bot._moderation_subsystem)
            assert instance.get_cog('Moderation') is bot._moderation_subsystem
            bot._moderation_subsystem.register_persistent_views(instance)
            views = {type(view).__name__: {item.custom_id for item in view.children}
                     for view in instance.persistent_views}
            assert views == {'LockdownEndView': {'lockdown_end'}, 'TrapAlertView': {'trap_unmute', 'trap_ban'}}
            assert all(v.is_persistent() and isinstance(v, bot._SafeView) for v in instance.persistent_views)
            assert bot.TrapAlertView.__module__ == 'cogs.moderation'
            assert bot.lock_cmd is bot._moderation_subsystem.components.lock_cmd
        finally:
            await instance.close()
    asyncio.run(run())


@pytest.mark.parametrize('command,required', [('lock_cmd', 2), ('unlock_cmd', 2), ('clear_cmd', 3),
                                               ('fixperms_cmd', 5), ('warn_cmd', 2)])  # fixperms ← C7: للمؤسس فقط
def test_staff_check_at_command_execution(command, required):
    async def run():
        actor = MagicMock(spec=discord.Member)
        i = interaction(guild=object(), user=actor)
        check = getattr(bot, command).checks[0]
        with patch.object(bot, 'staff_level', return_value=required - 1):
            assert not await check(i)
        i.response.send_message.assert_awaited_once()
        with patch.object(bot, 'staff_level', return_value=required):
            assert await check(i)
    asyncio.run(run())


def test_lock_and_unlock_save_and_restore_overwrites():
    async def run():
        # إصلاح M8: القفل بيغطي everyone + كل الرتب العلوية مع حفظ الحالة،
        # والفتح بيرجّع الـ overwrites المحفوظة بالظبط مش بس None لـ everyone/Verified.
        everyone = MagicMock(id=1, name='@everyone', position=0)
        everyone.is_default.return_value = True
        top_role = MagicMock(id=2, name='Top', position=30)
        top_role.is_default.return_value = False
        low_role = MagicMock(id=3, name='Low', position=2)
        low_role.is_default.return_value = False
        guild = SimpleNamespace(id=1, default_role=everyone,
                                roles=[everyone, top_role, low_role])
        guild.get_role = lambda rid: {1: everyone, 2: top_role, 3: low_role}.get(rid)
        ch = MagicMock(spec=discord.TextChannel)
        ch.id, ch.name, ch.mention = 5, 'synthetic-chat', '#synthetic'
        ch.edit = AsyncMock()
        ch.set_permissions = AsyncMock()
        # رتبة علوية معاها allow كتابة مخصوص — القفل لازم يسدها والفتح يرجّعها
        ch.overwrites = {top_role: discord.PermissionOverwrite(send_messages=True, embed_links=True)}
        # overwrites_for حقيقية على الـ mock — عشان الـ pairs المحفوظة تبقى أرقام فعلية
        def _ow_for(target):
            out = discord.PermissionOverwrite()
            for k, v in (ch.overwrites.get(target) or ()):
                setattr(out, k, v)
            return out
        ch.overwrites_for = _ow_for
        cfg_store = {}
        i = interaction(guild=guild, user=SimpleNamespace(mention='staff'), channel=ch)
        with (patch.object(bot, 'get_cfg', side_effect=lambda gid: cfg_store.setdefault(gid, {})),
              patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(cfg_store.setdefault(gid, {}))),
              patch.object(bot, 'get_role', return_value=None),
              patch.object(bot, 'log_action', new=AsyncMock())):
            await bot.lock_cmd.callback(i)
            locked_ows = ch.edit.await_args.kwargs['overwrites']
            assert locked_ows[everyone].send_messages is False
            assert locked_ows[top_role].send_messages is False
            assert locked_ows[top_role].embed_links is True   # القفل بيحافظ على باقي الـ allows الأصلية
            state = cfg_store[1]['channel_locks']['5']
            assert sorted(state['touched']) == [1, 2, 3]      # everyone + الرتب العلوية
            assert state['overwrites']['2']['allow'] == discord.Permissions(send_messages=True, embed_links=True).value
            ch.edit.reset_mock()
            await bot.unlock_cmd.callback(i)
            restored = ch.edit.await_args.kwargs['overwrites']
            assert restored[top_role] == discord.PermissionOverwrite(send_messages=True, embed_links=True)
            assert everyone not in restored                    # كان بيورث من القسم — القفل اترفع خالص
            assert low_role not in restored                    # مفيش overwrite سابق — اللي ضافه القفل اتشال
            assert cfg_store[1]['channel_locks'] == {}         # الحالة اتصفّرت بعد الفك الناجح
            assert 'اتفتح' in i.followup.send.await_args.args[0]
    asyncio.run(run())


def test_trap_buttons_require_staff_and_refuse_equal_or_exempt_target():
    async def run():
        target = SimpleNamespace(id=2, mention='member', edit=AsyncMock())
        guild = SimpleNamespace(get_member=lambda _id: target, ban=AsyncMock())
        actor = SimpleNamespace(id=3, mention='staff')
        message = SimpleNamespace(embeds=[discord.Embed(description='id:2')])
        i = interaction(guild=guild, user=actor, message=message)
        view = bot.TrapAlertView()
        with patch.object(bot, 'staff_level', return_value=1):
            await view.unmute.callback(i)
        target.edit.assert_not_awaited()
        with (patch.object(bot, 'staff_level', return_value=3), patch.object(bot, '_is_exempt', return_value=False)):
            await view.ban.callback(i)
        guild.ban.assert_not_awaited()
        with patch.object(bot, 'staff_level', return_value=2):
            await view.unmute.callback(i)
        target.edit.assert_awaited_once_with(timed_out_until=None, reason='فك تايم آوت من المصيدة')
    asyncio.run(run())


def test_lockdown_button_rechecks_staff():
    async def run():
        i = interaction(guild=object(), user=SimpleNamespace(mention='staff'))
        with (patch.object(bot, 'staff_level', return_value=2) as level,
              patch.object(bot, 'end_lockdown', new=AsyncMock(return_value=True)) as end):
            await bot.LockdownEndView().end.callback(i)
            end.assert_not_awaited()
            level.return_value = 3
            await bot.LockdownEndView().end.callback(i)
            end.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize('action,threshold', [(discord.AuditLogAction.channel_delete, 'ANTINUKE_OPS'),
                                               (discord.AuditLogAction.kick, 'ANTINUKE_MOD_OPS')])
def test_antinuke_threshold_and_owner_exemption(action, threshold):
    async def run():
        actor = SimpleNamespace(id=2, bot=False, mention='staff', edit=AsyncMock(), roles=[])
        guild = SimpleNamespace(id=10, owner_id=1, owner=None, name='synthetic',
                                get_member=lambda uid: actor if uid == 2 else None)
        entry = SimpleNamespace(guild=guild, user=actor, action=action)
        with (patch.object(bot, 'NUKE_AUDIT', {}), patch.object(bot.C, 'OWNER_IDS', set()),
              patch.object(bot, 'log_action', new=AsyncMock()),
              patch.object(bot, 'log_channel', new=AsyncMock(return_value=None)),
              patch.object(bot, 'staff_level', return_value=5),
              patch('cogs.moderation.operations.record_anti_nuke') as record):
            for _ in range(getattr(bot.C, threshold) - 1):
                await bot.handle_audit_entry(entry)
            actor.edit.assert_not_awaited()
            await bot.handle_audit_entry(entry)
            assert actor.edit.await_count == 2
            expected_bucket = 'infra' if threshold == 'ANTINUKE_OPS' else 'mod'
            assert record.call_args.args[:3] == (bot.C.DB_FILE, 10, expected_bucket)
            assert isinstance(record.call_args.kwargs['created_at'], float)
            actor.edit.reset_mock()
            entry.user = SimpleNamespace(id=1, bot=False)
            for _ in range(getattr(bot.C, threshold) + 1):
                await bot.handle_audit_entry(entry)
            actor.edit.assert_not_awaited()
            record.assert_called_once()
    asyncio.run(run())


def test_join_raid_threshold_only_targets_wave_and_skips_verified():
    async def run():
        # إصلاح M7: استثناء الموثّق بيتم برتبة حقيقية مفعولة عبر get_role — مش بمطابقة اسم حرفية
        verified_role = SimpleNamespace(id=7, name=bot.C.VERIFIED_ROLE)
        guild = SimpleNamespace(id=2, members=[], ban=AsyncMock(), roles=[verified_role])
        # إصلاح C1/H2: الحسابات الجديدة داخل الموجة تُكتَم مؤقتًا بدل الحظر الدائم
        members = [SimpleNamespace(id=n, guild=guild, bot=False, roles=[],
                                   created_at=datetime.now(UTC) - timedelta(days=1),
                                   avatar='https://cdn.example/custom.png',
                                   mention=f'<@{n}>', edit=AsyncMock())
                   for n in range(1, bot.C.JOIN_RAID_COUNT + 1)]
        members[0].roles = [verified_role]
        outsider = SimpleNamespace(id=99, guild=guild, bot=False, roles=[],
                                   created_at=datetime.now(UTC) - timedelta(days=1))
        guild.members = [*members, outsider]
        with (patch.object(bot, 'RAID_BUF', {}), patch.object(bot, 'get_cfg', return_value={}),
              patch.object(bot, '_is_exempt', return_value=False),
              patch.object(bot, 'log_action', new=AsyncMock()),
              patch.object(bot, 'start_lockdown', new=AsyncMock()) as lockdown):
            for m in members[:-1]:
                assert not await bot.handle_join_raid(m)
            guild.ban.assert_not_awaited()
            assert await bot.handle_join_raid(members[-1])
            lockdown.assert_awaited_once()
            guild.ban.assert_not_awaited()          # لا حظر دائم إطلاقًا — كتم مؤقت فقط
            banned = [call.args[0] for call in guild.ban.await_args_list]
            assert members[0] not in banned and outsider not in banned
            assert members[1].edit.await_count == 1   # الحسابات الجديدة اتحكمت
            assert 'timed_out_until' in members[1].edit.await_args.kwargs
            assert members[0].edit.await_count == 0  # الموثق ما اتلمس
    asyncio.run(run())


def test_mass_spam_lockdown_requires_distinct_attackers():
    async def run():
        guild = SimpleNamespace(id=3, ban=AsyncMock())
        channel = SimpleNamespace(id=4, purge=AsyncMock(), send=AsyncMock())
        def msg():
            return SimpleNamespace(guild=guild, channel=channel, content='<@1> <@2> <@3> <@4>',
                                   mentions=[], role_mentions=[], mention_everyone=False, id=6, delete=AsyncMock())
        users = [SimpleNamespace(id=n, mention='member', edit=AsyncMock(), send=AsyncMock())
                 for n in range(1, bot.C.MASS_SPAM_ATTACKERS + 1)]
        with (patch.object(bot, 'SPAM_BUF', {}), patch.object(bot, '_CROSS_CH_SPAM', {}),
              patch.object(bot, '_record_profanity_strike', new=AsyncMock(return_value=1)), patch.object(bot, 'LOCKDOWN_ATTACKERS', {}),
              patch.object(bot, '_is_exempt', return_value=False), patch.object(bot, 'staff_level', return_value=0),
              # إصلاح M2: _touch_lockdown بقت async تحت قفل الطوارئ — بتمرر بـ AsyncMock
              patch.object(bot, '_touch_lockdown', new=AsyncMock()), patch.object(bot, 'log_action', new=AsyncMock()),
              patch.object(bot, 'start_lockdown', new=AsyncMock()) as lockdown):
            for user in users[:-1]:
                assert await bot.handle_spam(msg(), user)
            lockdown.assert_not_awaited()
            assert await bot.handle_spam(msg(), users[-1])
            lockdown.assert_awaited_once()
            assert guild.ban.await_count == bot.C.MASS_SPAM_ATTACKERS
    asyncio.run(run())


def test_strike_decay_and_database_warnings_are_isolated():
    import asyncio
    import sqlite3
    # check_same_thread=False يعكس اتصال الإنتاج (SharedConnection) لأن
    # _record_profanity_strike تُنفّذ عبر asyncio.to_thread خارج حلقة الأحداث.
    db = sqlite3.connect(':memory:', check_same_thread=False)
    try:
        db.execute('CREATE TABLE profanity_strikes (guild_id INTEGER, user_id INTEGER, strikes INTEGER, '
                   'last_offense REAL, PRIMARY KEY(guild_id, user_id))')
        with patch.object(bot, '_db', db):
            async def run():
                assert await bot._record_profanity_strike(1, 2, now=100) == 1
                assert await bot._record_profanity_strike(1, 2, now=200) == 2
                assert await bot._record_profanity_strike(
                    1, 2, now=200 + bot.C.PROFANITY_DECAY_DAYS * 86400) == 1
            asyncio.run(run())
    finally:
        db.close()


def test_antinuke_separate_buckets_and_expired_window():
    async def run():
        now = [1000.0]
        actor = SimpleNamespace(id=2, bot=False, mention='staff', edit=AsyncMock(), roles=[])
        guild = SimpleNamespace(id=10, owner_id=1, owner=None, name='synthetic',
                                get_member=lambda uid: actor if uid == 2 else None)
        entry = SimpleNamespace(guild=guild, user=actor, action=discord.AuditLogAction.channel_delete)
        with (patch.object(bot, 'NUKE_AUDIT', {}), patch.object(bot.C, 'OWNER_IDS', set()),
              patch.object(bot, 'time', SimpleNamespace(time=lambda: now[0])),
              patch.object(bot, 'log_action', new=AsyncMock()),
              patch.object(bot, 'log_channel', new=AsyncMock(return_value=None))):
            await bot.handle_audit_entry(entry)
            entry.action = discord.AuditLogAction.kick
            await bot.handle_audit_entry(entry)
            actor.edit.assert_not_awaited()
            now[0] += bot.C.ANTINUKE_WINDOW + 1
            entry.action = discord.AuditLogAction.channel_delete
            await bot.handle_audit_entry(entry)
            actor.edit.assert_not_awaited()
    asyncio.run(run())


def test_forged_staff_name_does_not_pass_command_guard():
    async def run():
        guild = SimpleNamespace(id=1, owner_id=100)
        actor = MagicMock(spec=discord.Member)
        actor.guild, actor.id = guild, 2
        actor.roles = [SimpleNamespace(id=30, name=bot.C.CO_FOUNDER_ROLE)]
        i = interaction(guild=guild, user=actor)
        with (patch.object(bot.C, 'OWNER_IDS', set()),
              patch.object(bot, '_staff_role_records', return_value={bot.C.CO_FOUNDER_ROLE: 31})):
            assert not await bot.lock_cmd.checks[0](i)
            i.response.send_message.assert_awaited_once()
    asyncio.run(run())


def _manual_lock_fixture():
    everyone = MagicMock(id=1, name='@everyone', position=0)
    everyone.is_default.return_value = True
    guild = SimpleNamespace(id=1, default_role=everyone, roles=[everyone], get_role=lambda rid: everyone)
    ch = MagicMock(spec=discord.TextChannel)
    ch.id, ch.name, ch.mention = 5, 'chat', '#chat'
    ch.overwrites = {}
    ch.overwrites_for = lambda _: discord.PermissionOverwrite()
    ch.edit = AsyncMock()
    ch.set_permissions = AsyncMock()
    return guild, ch


def test_repeated_lock_does_not_replace_original_snapshot():
    async def run():
        guild, ch = _manual_lock_fixture()
        cfg = {1: {}}
        i = interaction(guild=guild, user=SimpleNamespace(mention='staff'), channel=ch)
        with (patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(cfg[gid])),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: cfg[gid]),
              patch.object(bot, 'log_action', new=AsyncMock())):
            await bot.lock_cmd.callback(i)
            snapshot = dict(cfg[1]['channel_locks']['5'])
            await bot.lock_cmd.callback(i)
        assert cfg[1]['channel_locks']['5'] == snapshot
        ch.edit.assert_awaited_once()
        assert 'لم نكرر القفل' in i.followup.send.await_args.args[0]
    asyncio.run(run())


def test_lock_capacity_never_evicts_existing_snapshots():
    async def run():
        guild, ch = _manual_lock_fixture()
        existing = {str(100 + n): {'phase': 'locked', 'touched': [], 'overwrites': {}} for n in range(64)}
        cfg = {1: {'channel_locks': dict(existing)}}
        i = interaction(guild=guild, user=SimpleNamespace(mention='staff'), channel=ch)
        with patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(cfg[gid])):
            await bot.lock_cmd.callback(i)
        ch.edit.assert_not_awaited()
        assert cfg[1]['channel_locks'] == existing
    asyncio.run(run())


def test_unlock_does_not_race_lock_application():
    async def run():
        guild, ch = _manual_lock_fixture()
        cfg = {1: {}}
        entered, resume = asyncio.Event(), asyncio.Event()
        async def delayed_edit(**_):
            entered.set()
            await resume.wait()
        ch.edit.side_effect = delayed_edit
        first = interaction(guild=guild, user=SimpleNamespace(mention='staff'), channel=ch)
        second = interaction(guild=guild, user=SimpleNamespace(mention='staff'), channel=ch)
        with (patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(cfg[gid])),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: cfg[gid]),
              patch.object(bot, 'log_action', new=AsyncMock())):
            task = asyncio.create_task(bot.lock_cmd.callback(first))
            await entered.wait()
            await bot.unlock_cmd.callback(second)
            assert 'يحتاج مراجعة' in second.followup.send.await_args.args[0]
            assert cfg[1]['channel_locks']['5']['phase'] == 'applying'
            resume.set()
            await task
        ch.edit.assert_awaited_once()
        assert cfg[1]['channel_locks']['5']['phase'] == 'locked'
    asyncio.run(run())


def test_unlock_failure_keeps_reservation_and_blocks_blind_retry():
    async def run():
        guild, ch = _manual_lock_fixture()
        ch.edit.side_effect = OSError('uncertain response')
        cfg = {1: {'channel_locks': {'5': {'phase': 'locked', 'touched': [1], 'overwrites': {}}}}}
        i = interaction(guild=guild, user=SimpleNamespace(mention='staff'), channel=ch)
        with (patch.object(bot, 'cfg_update', side_effect=lambda gid, fn: fn(cfg[gid])),
              patch.object(bot, 'get_cfg', side_effect=lambda gid: cfg[gid])):
            await bot.unlock_cmd.callback(i)
            await bot.unlock_cmd.callback(i)
        assert cfg[1]['channel_locks']['5']['phase'] == 'releasing'
        ch.edit.assert_awaited_once()
    asyncio.run(run())


def test_clear_acknowledges_deletes_once_and_audits_confirmed_count():
    async def run():
        ch = MagicMock(spec=discord.TextChannel)
        ch.mention = '#synthetic'
        actor = SimpleNamespace(id=5, mention='<@5>')
        i = interaction(guild=SimpleNamespace(id=1), user=actor, channel=ch)
        async def purge_after_ack(**kwargs):
            i.response.defer.assert_awaited_once_with(ephemeral=True)
            assert kwargs == {'limit': 4, 'reason': '/clear by user 5'}
            return [object(), object()]
        ch.purge = AsyncMock(side_effect=purge_after_ack)
        with patch.object(bot, 'log_action', new=AsyncMock()) as log_action:
            await bot.clear_cmd.callback(i, 4)
        ch.purge.assert_awaited_once()
        assert '**2**' in i.followup.send.await_args.args[0]
        assert i.followup.send.await_args.kwargs['ephemeral'] is True
        log_action.assert_awaited_once()
        assert '#synthetic' in log_action.await_args.args[2]
    asyncio.run(run())


@pytest.mark.parametrize('error', [TimeoutError('private'),
    discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'permission')])
def test_clear_failure_may_be_partial_and_is_never_retried(error):
    async def run():
        ch = MagicMock(spec=discord.TextChannel)
        ch.purge = AsyncMock(side_effect=error)
        i = interaction(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=5), channel=ch)
        with patch.object(bot, 'log_action', new=AsyncMock()) as log_action:
            await bot.clear_cmd.callback(i, 10)
        ch.purge.assert_awaited_once()
        response = i.followup.send.await_args.args[0]
        assert 'ربما حُذفت بعض' in response and 'قبل إعادة المحاولة' in response
        assert 'private' not in response
        log_action.assert_not_awaited()
    asyncio.run(run())


def test_clear_refuses_non_text_channel():
    async def run():
        i = interaction(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=5), channel=object())
        await bot.clear_cmd.callback(i, 10)
        assert 'للقنوات النصية فقط' in i.followup.send.await_args.args[0]
    asyncio.run(run())


def test_slowmode_acknowledges_and_audits_on_success():
    async def run():
        ch = MagicMock(spec=discord.TextChannel)
        ch.mention = '#synthetic'
        actor = SimpleNamespace(id=5, mention='<@5>')
        i = interaction(guild=SimpleNamespace(id=1), user=actor, channel=ch)
        async def edit_after_ack(**kwargs):
            i.response.defer.assert_awaited_once_with()
            assert kwargs == {'slowmode_delay': 15, 'reason': 'slowmode by user 5'}
        ch.edit = AsyncMock(side_effect=edit_after_ack)
        with patch.object(bot, 'log_action', new=AsyncMock()) as log_action:
            await bot.slowmode_cmd.callback(i, 15)
        ch.edit.assert_awaited_once()
        assert 'السلو مود' in i.followup.send.await_args.args[0]
        # [سياسة الرسائل] رد النجاح ظاهر للأعضاء لكنه ملزم بالتنظيف التلقائي (F-17).
        assert i.followup.send.await_args.kwargs.get('delete_after') == 120
        log_action.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize(('error', 'expected'), [
    (TimeoutError('private details'), 'تعذّر تأكيد'),
    (discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'denied'), 'صلاحية'),
])
def test_slowmode_failure_no_automatic_retry_or_false_success(error, expected):
    async def run():
        ch = MagicMock(spec=discord.TextChannel)
        ch.edit = AsyncMock(side_effect=error)
        i = interaction(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=5), channel=ch)
        with patch.object(bot, 'log_action', new=AsyncMock()) as log_action:
            await bot.slowmode_cmd.callback(i, 15)
        ch.edit.assert_awaited_once()
        response = i.followup.send.await_args.args[0]
        assert expected in response and 'private details' not in response
        log_action.assert_not_awaited()
    asyncio.run(run())
