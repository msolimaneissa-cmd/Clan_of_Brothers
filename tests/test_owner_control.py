"""Owner control: synthetic identities, no Discord or production DB."""
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot
from db import control_access, schema


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path('migrations').glob('*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text(encoding='utf-8'))
        schema.initialize_schema(conn, bot.C.PLATFORM_META)
        conn.execute('INSERT INTO trusted_staff_roles(guild_id,role_name,role_id) VALUES(?,?,?)',
                     (1, bot.C.FOUNDER_ROLE, 42))
    return path


def member(uid, roles=()):
    item = MagicMock(spec=discord.Member)
    item.id = uid
    item.bot = False
    item.guild = SimpleNamespace(id=1)
    item.roles = [SimpleNamespace(id=role) for role in roles]
    return item


def interaction(user, guild=None):
    return SimpleNamespace(guild=guild or SimpleNamespace(id=1, owner_id=100), user=user,
                           response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


@pytest.mark.asyncio
async def test_owner_and_recorded_founder_only(database):
    check = bot._admin_subsystem.components.control_authorized
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [101])):
        assert not await check(interaction(member(100)))
        assert await check(interaction(member(101)))
        assert await check(interaction(member(102, [42])))
        assert not await check(interaction(member(103, [43])))
        assert not await check(interaction(member(102, [42]), SimpleNamespace(id=2, owner_id=100)))
        assert not await check(interaction(member(102, [42])), requester_id=99)
        assert not await check(interaction(SimpleNamespace(id=100, roles=[], bot=False)))


@pytest.mark.asyncio
async def test_missing_database_does_not_authorize_fake_founder(tmp_path):
    path = str(tmp_path / 'missing')
    with (patch.object(bot.C, 'DB_FILE', path), patch.object(bot.C, 'OWNER_IDS', [])):
        assert not await bot._admin_subsystem.components.control_authorized(interaction(member(102, [42])))
    assert not Path(path).exists()


@pytest.mark.asyncio
async def test_command_and_button_recheck_authorization(database):
    cmd = bot._admin_subsystem.components.control_cmd
    view_cls = bot._admin_subsystem.components.OwnerControlView
    i = interaction(member(102, [42]))
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        await cmd.callback(i)
        assert i.response.send_message.await_args.kwargs['ephemeral']
        view = i.response.send_message.await_args.kwargs['view']
        assert isinstance(view, view_cls)
        i.user.roles = []
        assert not await view.interaction_check(i)
        assert 'للمالك فقط' in i.response.send_message.await_args.args[0]
        button = view.children[0]
        i.response.send_message.reset_mock()
        await button.callback(i)
        i.response.defer.assert_not_awaited()
        assert 'للمالك فقط' in i.response.send_message.await_args.args[0]


def test_role_lookup_is_guild_scoped(database):
    assert control_access.founder_role_id(database, 1, bot.C.FOUNDER_ROLE) == 42
    assert control_access.founder_role_id(database, 2, bot.C.FOUNDER_ROLE) is None
    assert bot.bot.tree.get_command('control') is bot.control_cmd


@pytest.mark.asyncio
async def test_owner_can_update_game_and_recheck_after_revocation(database):
    from content_game_preferences import read

    cls = bot._admin_subsystem.components.ControlGameActions
    i = interaction(member(102, [42]))
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        view = cls(102, 1, 'cs2')  # إصلاح L24: guild_id إلزامي
        await view.apply(i, True)
        assert read(database, 1, 'cs2') is True
        i.user.roles = []
        await view.apply(i, False)
        assert read(database, 1, 'cs2') is True
        assert 'للمالك فقط' in i.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_source_toggle_rechecks_channel_and_fails_closed(database):
    import guild_content_settings as settings

    with sqlite3.connect(database) as conn:
        conn.execute("INSERT INTO guild_content_settings(guild_id,source,channel_id,enabled,updated_at) "
                     "VALUES(1,'steamnews-cs2',500,0,1)")
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 500
    guild = SimpleNamespace(id=1, owner_id=100, get_channel=lambda _id: channel)
    channel.guild = guild
    guild.me = object()
    channel.permissions_for.return_value = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)
    i = interaction(member(102, [42]), guild)
    cls = bot._admin_subsystem.components.ControlSourceActions
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        await cls(102, 1, 'steamnews-cs2').apply(i, True)
        assert settings.read(database, 1, 'steamnews-cs2') == (500, 0)
        confirmation = i.followup.send.await_args.kwargs['view']
        assert isinstance(confirmation, bot._admin_subsystem.components.ControlSourceConfirm)
        await confirmation.confirm.callback(i)
        assert settings.read(database, 1, 'steamnews-cs2') == (500, 1)
        channel.permissions_for.return_value.embed_links = False
        await cls(102, 1, 'steamnews-cs2').apply(i, True)
        assert 'الوجهة غير متاحة' in i.followup.send.await_args.args[0]
        i.user.roles = []
        await cls(102, 1, 'steamnews-cs2').apply(i, False)
        assert settings.read(database, 1, 'steamnews-cs2') == (500, 1)


@pytest.mark.asyncio
async def test_control_epic_toggle_requires_current_authorization_and_configured_channel(database):
    import guild_content_settings as settings

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 500
    guild = SimpleNamespace(id=1, get_channel=lambda cid: channel if cid == 500 else None, me=object())
    channel.guild = guild
    channel.permissions_for.return_value = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)
    i = interaction(member(102, [42]), guild)
    cls = bot._admin_subsystem.components.ControlSourceActions
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        await cls(102, 1, 'epic-free').apply(i, True)
        assert settings.read(database, 1, 'epic-free') == (None, 0)
        settings.configure_disabled(database, 1, 'epic-free', 500)
        await cls(102, 1, 'epic-free').apply(i, True)
        assert settings.read(database, 1, 'epic-free') == (500, 0)
        confirmation = i.followup.send.await_args.kwargs['view']
        await confirmation.confirm.callback(i)
        assert settings.read(database, 1, 'epic-free') == (500, 1)
        i.user.roles = []
        await cls(102, 1, 'epic-free').apply(i, False)
        assert settings.read(database, 1, 'epic-free') == (500, 1)


@pytest.mark.asyncio
async def test_dynamic_game_publish_and_delete_each_need_separate_confirmation(database):
    import dynamic_news_games

    with sqlite3.connect(database) as conn:
        conn.execute(
            "INSERT INTO guild_dynamic_news_games "
            "(guild_id,app_id,game_name,channel_id,enabled,updated_at) "
            "VALUES(1,730,'Synthetic Game',500,0,1)"
        )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 500
    guild = SimpleNamespace(id=1, owner_id=100, me=object(), get_channel=lambda _id: channel)
    channel.guild = guild
    channel.permissions_for.return_value = SimpleNamespace(
        view_channel=True, send_messages=True, embed_links=True)
    i = interaction(member(102, [42]), guild)
    components = bot._admin_subsystem.components
    action = components.ControlDynamicGameActions(102, 1, 730)
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        await action.apply(i, 'enable')
        assert dynamic_news_games.read(database, 1, 730)[2] is False
        publish_confirmation = i.followup.send.await_args.kwargs['view']
        assert isinstance(publish_confirmation, components.ControlDynamicGameConfirm)
        await publish_confirmation.confirm.callback(i)
        assert dynamic_news_games.read(database, 1, 730)[2] is True

        await action.apply(i, 'delete')
        assert dynamic_news_games.read(database, 1, 730) is not None
        delete_confirmation = i.followup.send.await_args.kwargs['view']
        assert isinstance(delete_confirmation, components.ControlDynamicGameConfirm)
        await delete_confirmation.confirm.callback(i)
        assert dynamic_news_games.read(database, 1, 730) is None
        await delete_confirmation.confirm.callback(i)
        assert dynamic_news_games.read(database, 1, 730) is None


@pytest.mark.asyncio
async def test_source_publish_confirmation_rechecks_fresh_state_and_authorization(database):
    import guild_content_settings as settings

    with sqlite3.connect(database) as conn:
        conn.execute(
            "INSERT INTO guild_content_settings(guild_id,source,channel_id,enabled,updated_at) "
            "VALUES(1,'steamnews-cs2',500,0,1)")
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 500
    guild = SimpleNamespace(id=1, owner_id=100, me=object(), get_channel=lambda _id: channel)
    channel.guild = guild
    channel.permissions_for.return_value = SimpleNamespace(
        view_channel=True, send_messages=True, embed_links=True)
    i = interaction(member(102, [42]), guild)
    components = bot._admin_subsystem.components
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        await components.ControlSourceActions(102, 1, 'steamnews-cs2').apply(i, True)
        confirmation = i.followup.send.await_args.kwargs['view']
        assert isinstance(confirmation, components.ControlSourceConfirm)
        changed = settings.read(database, 1, 'steamnews-cs2')
        settings.set_enabled(database, 1, 'steamnews-cs2', changed[0], True)
        await confirmation.confirm.callback(i)
        assert settings.read(database, 1, 'steamnews-cs2') == (500, 1)
        assert 'تغيّرت الوجهة أو حالة المصدر' in i.followup.send.await_args.args[0]

        settings.set_enabled(database, 1, 'steamnews-cs2', 500, False)
        await components.ControlSourceActions(102, 1, 'steamnews-cs2').apply(i, True)
        confirmation = i.followup.send.await_args.kwargs['view']
        i.user.roles = []
        await confirmation.confirm.callback(i)
        assert settings.read(database, 1, 'steamnews-cs2') == (500, 0)
        assert 'للمالك فقط' in i.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_update_confirmation_double_click_can_start_only_one_mutation(database):
    import asyncio

    user_a = member(102, [42])
    user_b = member(102, [42])
    guild = SimpleNamespace(id=1, owner_id=100)
    first = interaction(user_a, guild)
    second = interaction(user_b, guild)
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', []),
          patch.object(bot, 'preview_gateway_permissions', return_value=[]),
          patch.object(bot, 'run_fixperms', new=AsyncMock(return_value=(1, []))) as fixperms):
        await bot.update_cmd.callback(first, scope='perms')
        confirm = first.followup.send.await_args.kwargs['view']
        await asyncio.gather(
            confirm.confirm.callback(first),
            confirm.confirm.callback(second),
        )
        fixperms.assert_awaited_once()
        assert first.response.defer.await_count + second.response.defer.await_count == 2
        assert first.followup.send.await_count + second.followup.send.await_count == 2
        assert first.response.send_message.await_count + second.response.send_message.await_count == 1


@pytest.mark.asyncio
async def test_control_ledger_buttons_are_private_read_only_and_recheck(database):
    import content_outbox
    from db import mvp_audit

    i = interaction(member(102, [42]))
    cls = bot._admin_subsystem.components.OwnerControlView
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', []),
          patch.object(content_outbox, 'audit', return_value=({'reserved': 1, 'unknown': 2, 'sent': 0,
                                                             'invalid': 0, 'shared_message': 0}, True)) as audit,
          patch.object(mvp_audit, 'pending_cases', return_value=([('day', 'key', 'sending', None, None, None)], False)) as mvp):
        view = cls(102)
        await view.outbox_status.callback(i)
        assert 'المجهول: 2' in i.followup.send.await_args.args[0]
        assert i.followup.send.await_args.kwargs['ephemeral']
        await view.mvp_status.callback(i)
        assert 'مراجعة: 1' in i.followup.send.await_args.args[0]
        i.user.roles = []
        await view.outbox_status.callback(i)
        await view.mvp_status.callback(i)
        assert audit.call_count == 1 and mvp.call_count == 1
        assert 'للمالك فقط' in i.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_confirmed_fixperms_is_one_shot_and_rechecks_founder(database):
    i = interaction(member(102, [42]))
    components = bot._admin_subsystem.components
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', []),
          patch.object(bot, 'run_fixperms', new=AsyncMock(return_value=(3, []))) as repair):
        panel = components.OwnerControlView(102)
        await panel.fix_permissions.callback(i)
        confirm = i.response.send_message.await_args.kwargs['view']
        repair.assert_not_awaited()
        i.user.roles = []
        await confirm.confirm.callback(i)
        repair.assert_not_awaited()
        i.user.roles = [SimpleNamespace(id=42)]
        await confirm.confirm.callback(i)
        repair.assert_awaited_once_with(i.guild)
        await confirm.confirm.callback(i)
        repair.assert_awaited_once()


@pytest.mark.asyncio
async def test_fixperms_uncertain_result_is_not_retried_and_guild_is_bound(database):
    i = interaction(member(102, [42]))
    cls = bot._admin_subsystem.components.ControlFixPermissionsConfirm
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', []),
          patch.object(bot, 'run_fixperms', new=AsyncMock(side_effect=OSError('simulated'))) as repair):
        view = cls(102, 2)
        await view.confirm.callback(i)
        repair.assert_not_awaited()
        view = cls(102, 1)
        await view.confirm.callback(i)
        assert 'تعذّر تأكيد النتيجة' in i.followup.send.await_args.args[0]
        await view.confirm.callback(i)
        repair.assert_awaited_once()


@pytest.mark.asyncio
async def test_channels_tab_navigation_and_room_audit_rechecks_authorization(database):
    import game_room_identity

    i = interaction(member(102, [42]))
    components = bot._admin_subsystem.components
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', []),
          patch.object(game_room_identity, 'read_report', return_value=({}, [], True, {})) as audit):
        panel = components.OwnerControlView(102)
        await panel.channels_tab.callback(i)
        view = i.response.send_message.await_args.kwargs['view']
        assert isinstance(view, components.ControlStructureView)
        assert i.response.send_message.await_args.kwargs['ephemeral']
        await view.rooms.callback(i)
        assert 'العينة مقطوعة' in i.followup.send.await_args.args[0]
        assert i.followup.send.await_args.kwargs['allowed_mentions'].to_dict()['parse'] == []
        i.user.roles = []
        await view.rooms.callback(i)
        audit.assert_called_once()
        assert 'للمالك فقط' in i.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_channel_confirmation_revalidates_role_channel_and_prior_state(database):
    import guild_content_settings as settings

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 500
    guild = SimpleNamespace(id=1, me=object(), get_channel=lambda cid: channel if cid == 500 else None)
    channel.guild = guild
    channel.permissions_for.return_value = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)
    i = interaction(member(102, [42]), guild)
    cls = bot._admin_subsystem.components.ControlDestinationConfirm
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        settings.configure_disabled(database, 1, 'epic-free', 400)
        settings.set_enabled(database, 1, 'epic-free', 400, True)
        view = cls(102, 1, 500, (400, 1))
        i.user.roles = []
        await view.confirm.callback(i)
        assert settings.read(database, 1, 'epic-free') == (400, 1)
        i.user.roles = [SimpleNamespace(id=42)]
        channel.permissions_for.return_value.embed_links = False
        await view.confirm.callback(i)
        assert settings.read(database, 1, 'epic-free') == (400, 1)
        channel.permissions_for.return_value.embed_links = True
        view = cls(102, 1, 500, (400, 1))
        settings.set_enabled(database, 1, 'epic-free', 400, False)
        await view.confirm.callback(i)
        assert settings.read(database, 1, 'epic-free') == (400, 0)
        view = cls(102, 1, 500, (400, 0))
        await view.confirm.callback(i)
        assert settings.read(database, 1, 'epic-free') == (500, 0)
        await view.confirm.callback(i)
        assert settings.read(database, 1, 'epic-free') == (500, 0)


@pytest.mark.asyncio
async def test_channel_confirmation_rejects_cross_guild(database):
    import guild_content_settings as settings

    i = interaction(member(102, [42]))
    cls = bot._admin_subsystem.components.ControlDestinationConfirm
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        await cls(102, 2, 500, (None, 0)).confirm.callback(i)
        assert settings.read(database, 1, 'epic-free') == (None, 0)


@pytest.mark.asyncio
async def test_channels_tab_select_requires_confirmation_before_destination_write(database):
    import guild_content_settings as settings

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 500
    guild = SimpleNamespace(id=1, me=object(), get_channel=lambda cid: channel if cid == 500 else None)
    channel.guild = guild
    channel.permissions_for.return_value = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)
    i = interaction(member(102, [42]), guild)
    cls = bot._admin_subsystem.components.ControlStructureView
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        view = cls(102, 1)
        view.choose_destination._values = [channel]
        await view.choose_destination.callback(i)
        assert settings.read(database, 1, 'epic-free') == (None, 0)
        confirm = i.followup.send.await_args.kwargs['view']
        await confirm.confirm.callback(i)
        assert settings.read(database, 1, 'epic-free') == (500, 0)


@pytest.mark.asyncio
async def test_channels_tab_fixperms_requires_explicit_confirmation(database):
    i = interaction(member(102, [42]))
    components = bot._admin_subsystem.components
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', []),
          patch.object(bot, 'run_fixperms', new=AsyncMock(return_value=(1, []))) as repair):
        view = components.ControlStructureView(102, 1)
        await view.fixperms.callback(i)
        repair.assert_not_awaited()
        confirm = i.response.send_message.await_args.kwargs['view']
        i.user.roles = []
        await confirm.confirm.callback(i)
        repair.assert_not_awaited()


@pytest.mark.asyncio
async def test_new_source_destination_confirmation_authorization(database):
    import guild_content_settings as settings

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 500
    guild = SimpleNamespace(id=1, me=object(), get_channel=lambda cid: channel if cid == 500 else None)
    channel.guild = guild
    channel.permissions_for.return_value = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)
    i = interaction(member(102, [42]), guild)
    cls = bot._admin_subsystem.components.ControlDestinationConfirm
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        view = cls(102, 1, 500, (None, 0), 'steam-free')
        i.user.roles = []
        await view.confirm.callback(i)
        assert settings.read(database, 1, 'steam-free') == (None, 0)
        i.user.roles = [SimpleNamespace(id=42)]
        await view.confirm.callback(i)
        assert settings.read(database, 1, 'steam-free') == (500, 0)
        await view.confirm.callback(i)
        assert settings.read(database, 1, 'epic-free') == (None, 0)


@pytest.mark.asyncio
async def test_room_pin_confirm_rechecks_role_and_is_one_shot(database):
    from db import room_control

    with sqlite3.connect(database) as db:
        db.execute('INSERT INTO game_rooms (guild_id,channel_id,owner_id,created_at,name_pinned) '
                   'VALUES (1,500,3,4.0,0)')
    channel = MagicMock(spec=discord.VoiceChannel)
    channel.id = 500
    guild = SimpleNamespace(id=1, get_channel=lambda cid: channel if cid == 500 else None)
    channel.guild = guild
    i = interaction(member(102, [42]), guild)
    cls = bot._admin_subsystem.components.ControlRoomPinConfirm
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        snapshot = room_control.read_pin(database, 1, 500)
        view = cls(102, 1, 500, snapshot)
        i.user.roles = []
        await view.confirm.callback(i)
        assert room_control.read_pin(database, 1, 500)[2] == 0
        i.user.roles = [SimpleNamespace(id=42)]
        await view.confirm.callback(i)
        assert room_control.read_pin(database, 1, 500)[2] == 1
        await view.confirm.callback(i)
        assert room_control.read_pin(database, 1, 500)[2] == 1


@pytest.mark.asyncio
async def test_audit_tabs_confirm_recheck_and_cancel(database):
    components = bot._admin_subsystem.components
    i = interaction(member(102, [42]))
    audit = SimpleNamespace(callback=AsyncMock())
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', []),
          patch.object(bot, 'panel_audit_cmd', audit)):
        owner = components.OwnerControlView(102)
        await owner.audits_tab.callback(i)
        tab = i.response.send_message.await_args.kwargs['view']
        assert isinstance(tab, components.ControlAuditView)
        await tab.panels.callback(i)
        confirm = i.response.send_message.await_args.kwargs['view']
        audit.callback.assert_not_awaited()
        i.user.roles = []
        await confirm.confirm.callback(i)
        audit.callback.assert_not_awaited()
        i.user.roles = [SimpleNamespace(id=42)]
        await confirm.confirm.callback(i)
        audit.callback.assert_awaited_once_with(i)
        await confirm.confirm.callback(i)
        audit.callback.assert_awaited_once()
        await tab.panels.callback(i)
        confirm = i.response.send_message.await_args.kwargs['view']
        await confirm.cancel.callback(i)
        await confirm.confirm.callback(i)
        audit.callback.assert_awaited_once()
        wrong = interaction(member(102, [42]), SimpleNamespace(id=2))
        await tab.panels.callback(wrong)
        assert 'للمالك فقط' in wrong.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_health_tab_routes_only_read_only_scope_and_rechecks(database):
    i = interaction(member(102, [42]))
    components = bot._admin_subsystem.components
    update = SimpleNamespace(callback=AsyncMock())
    health = SimpleNamespace(callback=AsyncMock())
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', []),
          patch.object(bot, 'update_cmd', update), patch.object(bot, 'health_cmd', health)):
        await components.OwnerControlView(102).health_tab.callback(i)
        view = i.response.send_message.await_args.kwargs['view']
        assert isinstance(view, components.ControlHealthView)
        await view.schema.callback(i)
        await view.mvp.callback(i)
        await view.health.callback(i)
        assert update.callback.await_args_list[0].args == (i, 'preview_schema')
        assert update.callback.await_args_list[1].args == (i, 'preview_mvp')
        health.callback.assert_awaited_once_with(i)
        i.user.roles = []
        await view.health.callback(i)
        health.callback.assert_awaited_once()


@pytest.mark.asyncio
async def test_structure_confirmed_audits_bind_guild(database):
    i = interaction(member(102, [42]))
    cls = bot._admin_subsystem.components.ControlStructureView
    audit = SimpleNamespace(callback=AsyncMock())
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', []),
          patch.object(bot, 'game_room_audit_cmd', audit)):
        view = cls(102, 1)
        await view.rooms_audit.callback(i)
        confirm = i.response.send_message.await_args.kwargs['view']
        wrong = interaction(member(102, [42]), SimpleNamespace(id=2))
        await confirm.confirm.callback(wrong)
        audit.callback.assert_not_awaited()
        await confirm.confirm.callback(i)
        audit.callback.assert_awaited_once_with(i)


@pytest.mark.asyncio
async def test_room_controls_confirm_success_stale_role_and_ambiguous_discord(database):
    from db import room_control

    with sqlite3.connect(database) as db:
        db.execute('INSERT INTO game_rooms (guild_id,channel_id,owner_id,created_at) VALUES (1,500,3,4.0)')
    channel = MagicMock(spec=discord.VoiceChannel)
    channel.id = 500
    channel.edit = AsyncMock()
    channel.permissions_for.return_value.manage_channels = True
    guild = SimpleNamespace(id=1, me=object(), get_channel=lambda cid: channel if cid == 500 else None)
    channel.guild = guild
    i = interaction(member(102, [42]), guild)
    cls = bot._admin_subsystem.components.ControlRoomSettingsConfirm
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', []),
          patch.object(bot, '_gr_build_overwrites', return_value={}) as build):
        snapshot = room_control.read_controls(database, 1, 500)
        confirm = cls(102, 1, 500, snapshot, True, 4)
        i.user.roles = []
        await confirm.confirm.callback(i)
        channel.edit.assert_not_awaited()
        i.user.roles = [SimpleNamespace(id=42)]
        await confirm.confirm.callback(i)
        channel.edit.assert_awaited_once()
        assert room_control.read_controls(database, 1, 500)[3:5] == (1, 4)
        await confirm.confirm.callback(i)
        channel.edit.assert_awaited_once()
        stale = cls(102, 1, 500, snapshot, False, 2)
        await stale.confirm.callback(i)
        channel.edit.assert_awaited_once()
        assert build.call_count == 1
        snapshot = room_control.read_controls(database, 1, 500)
        channel.edit.side_effect = TimeoutError('ambiguous')
        uncertain = cls(102, 1, 500, snapshot, False, 2)
        await uncertain.confirm.callback(i)
        assert room_control.read_controls(database, 1, 500) == snapshot
        assert 'غير مؤكدة' in i.followup.send.await_args.args[0]
        await uncertain.confirm.callback(i)
        assert channel.edit.await_count == 2


@pytest.mark.asyncio
async def test_room_controls_race_after_discord_edit_reports_uncertainty(database):
    from db import room_control

    with sqlite3.connect(database) as db:
        db.execute('INSERT INTO game_rooms (guild_id,channel_id,owner_id,created_at) VALUES (1,500,3,4.0)')
    channel = MagicMock(spec=discord.VoiceChannel)
    channel.id = 500
    channel.permissions_for.return_value.manage_channels = True
    guild = SimpleNamespace(id=1, me=object(), get_channel=lambda cid: channel if cid == 500 else None)
    channel.guild = guild

    async def race(**kwargs):
        with sqlite3.connect(database) as db:
            db.execute('UPDATE game_rooms SET limit_n=8 WHERE channel_id=500')

    channel.edit = AsyncMock(side_effect=race)
    i = interaction(member(102, [42]), guild)
    cls = bot._admin_subsystem.components.ControlRoomSettingsConfirm
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', []),
          patch.object(bot, '_gr_build_overwrites', return_value={})):
        snapshot = room_control.read_controls(database, 1, 500)
        view = cls(102, 1, 500, snapshot, True, 4)
        await view.confirm.callback(i)
        assert room_control.read_controls(database, 1, 500)[3:5] == (0, 8)
        assert 'غير مؤكدة' in i.followup.send.await_args.args[0]
        await view.confirm.callback(i)
        channel.edit.assert_awaited_once()


@pytest.mark.asyncio
async def test_room_settings_modal_requires_confirmation(database):
    from db import room_control

    with sqlite3.connect(database) as db:
        db.execute('INSERT INTO game_rooms (guild_id,channel_id,owner_id,created_at) VALUES (1,500,3,4.0)')
    i = interaction(member(102, [42]))
    cls = bot._admin_subsystem.components.ControlRoomSettingsModal
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        modal = cls(102, 1, 500)
        modal.locked.component._value = '1'
        modal.limit.component._value = '5'
        await modal.on_submit(i)
        assert isinstance(i.followup.send.await_args.kwargs['view'],
                          bot._admin_subsystem.components.ControlRoomSettingsConfirm)
        assert room_control.read_controls(database, 1, 500)[3:5] == (0, 0)
        i.user.roles = []
        await modal.on_submit(i)
        assert 'للمالك فقط' in i.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_shop_control_modals_create_edit_and_disable_with_rechecks(database):
    from db import shop_control

    components = bot._admin_subsystem.components
    i = interaction(member(102, [42]))
    i.response.send_modal = AsyncMock()
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        audit = components.ControlAuditView(102, 1)
        await audit.shop.callback(i)
        tab = i.response.send_message.await_args.kwargs['view']
        await tab.add.callback(i)
        modal = i.response.send_modal.await_args.args[0]
        assert isinstance(modal, components.ControlShopCreateModal)
        for field, value in ((modal.seller, '103'), (modal.service_title, 'test'),
                             (modal.description, 'description'), (modal.price, '10'), (modal.contact, 'contact')):
            field.component._value = value
        await modal.on_submit(i)
        confirm = i.response.send_message.await_args.kwargs['view']
        with sqlite3.connect(database) as db:
            assert db.execute('SELECT count(*) FROM services').fetchone() == (0,)
        i.user.roles = []
        await confirm.confirm.callback(i)
        with sqlite3.connect(database) as db:
            assert db.execute('SELECT count(*) FROM services').fetchone() == (0,)
        i.user.roles = [SimpleNamespace(id=42)]
        await confirm.confirm.callback(i)
        sid = 1
        snapshot = shop_control.read(database, 1, sid)
        assert snapshot[7] == 0
        await confirm.confirm.callback(i)
        with sqlite3.connect(database) as db:
            assert db.execute('SELECT count(*) FROM services').fetchone() == (1,)
        await tab.edit.callback(i)
        edit = i.response.send_modal.await_args.args[0]
        for field, value in ((edit.service, '1'), (edit.service_title, 'updated'),
                             (edit.description, 'new'), (edit.price, '20'), (edit.contact, 'contact')):
            field.component._value = value
        await edit.on_submit(i)
        edit_confirm = i.followup.send.await_args.kwargs['view']
        await edit_confirm.confirm.callback(i)
        assert shop_control.read(database, 1, sid)[1] == 'updated'
        await tab.status.callback(i)
        status = i.response.send_modal.await_args.args[0]
        status.service.component._value, status.status.component._value = '1', '1'
        await status.on_submit(i)
        enable = i.followup.send.await_args.kwargs['view']
        await enable.confirm.callback(i)
        assert shop_control.read(database, 1, sid)[7] == 1
        status = components.ControlShopStatusModal(102, 1)
        status.service.component._value, status.status.component._value = '1', '0'
        await status.on_submit(i)
        disable = i.followup.send.await_args.kwargs['view']
        await disable.confirm.callback(i)
        assert shop_control.read(database, 1, sid)[7] == 0


@pytest.mark.asyncio
async def test_reconciliation_modal_confirmation_rechecks_founder_and_writes_audit(database):
    from db import admin_reconciliation as reconcile

    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO content_outbox VALUES (1,'steam-free','123',500,'unknown',?,NULL,10)", ('a' * 32,))
    i = interaction(member(102, [42]))
    i.response.send_modal = AsyncMock()
    components = bot._admin_subsystem.components
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        health = components.ControlHealthView(102, 1)
        await health.reconcile.callback(i)
        view = i.response.send_message.await_args.kwargs['view']
        await view.outbox.callback(i)
        modal = i.response.send_modal.await_args.args[0]
        for field, value in ((modal.identity, 'steam-free|123'), (modal.action, 'fail'),
                             (modal.reason, 'independent review'), (modal.evidence, 'CASE-42'),
                             (modal.attestation, 'STOPPED')):
            field.component._value = value
        await modal.on_submit(i)
        confirmation = i.followup.send.await_args.kwargs['view']
        with sqlite3.connect(database) as db:
            assert db.execute('SELECT count(*) FROM admin_reconciliation_audit').fetchone() == (0,)
        i.user.roles = []
        await confirmation.confirm.callback(i)
        with sqlite3.connect(database) as db:
            assert db.execute('SELECT count(*) FROM admin_reconciliation_audit').fetchone() == (0,)
        i.user.roles = [SimpleNamespace(id=42)]
        await confirmation.confirm.callback(i)
        assert reconcile.read(database, 1, 'outbox', ('steam-free', '123'))[0] == 'unknown'
        with sqlite3.connect(database) as db:
            assert db.execute('SELECT actor_id,action,evidence FROM admin_reconciliation_audit').fetchone() == (102, 'fail', 'CASE-42')
        await confirmation.confirm.callback(i)
        with sqlite3.connect(database) as db:
            assert db.execute('SELECT count(*) FROM admin_reconciliation_audit').fetchone() == (1,)


@pytest.mark.asyncio
async def test_reconciliation_rejects_invalid_attestation_and_wrong_guild(database):
    components = bot._admin_subsystem.components
    i = interaction(member(102, [42]))
    modal = components.ControlReconcileModal(102, 1, 'shop')
    for field, value in ((modal.identity, '7|' + 'b' * 32), (modal.action, 'release'),
                         (modal.reason, 'reason'), (modal.evidence, 'CASE-42'),
                         (modal.attestation, 'RUNNING')):
        field.component._value = value
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        await modal.on_submit(i)
        assert 'غير صالحة' in i.response.send_message.await_args.args[0]
        wrong = interaction(member(102, [42]), SimpleNamespace(id=2))
        modal.attestation.component._value = 'STOPPED'
        await modal.on_submit(wrong)
        assert 'للمالك فقط' in wrong.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_reconciliation_history_is_guild_scoped_and_revocation_blocks(database):
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO admin_reconciliation_audit "
                   "(guild_id,actor_id,record_type,record_key,attempt_id,action,reason,evidence,created_at) "
                   "VALUES (1,102,'shop','[7,123]','nonce','release','review','CASE-42',20)")
        db.execute("INSERT INTO admin_reconciliation_audit "
                   "(guild_id,actor_id,record_type,record_key,attempt_id,action,reason,evidence,created_at) "
                   "VALUES (2,102,'shop','[8,123]','nonce','release','review','PRIVATE-OTHER',20)")
    i = interaction(member(102, [42]))
    view = bot._admin_subsystem.components.ControlReconcileView(102, 1)
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        await view.history.callback(i)
        assert 'CASE-42' in i.followup.send.await_args.args[0]
        assert 'PRIVATE-OTHER' not in i.followup.send.await_args.args[0]
        i.followup.send.reset_mock()
        i.user.roles = []
        await view.history.callback(i)
        i.followup.send.assert_not_awaited()
        assert 'للمالك فقط' in i.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_stuck_ticket_settle_via_control_panel(database):
    """إصلاح I11: التسوية الإدارية تدعم التذاكر العالقة عبر المسار المدعوم settle_stuck."""
    import time as _time

    stale = _time.time() - 3600
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO ticket_lifecycle (guild_id, channel_id, opener_id, kind, state, "
                   "close_attempted_at) VALUES (1, 555, 200, 'support', 'closing', ?)", (stale,))
    components = bot._admin_subsystem.components
    i = interaction(member(102, [42]))
    modal = components.ControlReconcileModal(102, 1, 'ticket_lifecycle')
    assert modal.identity.component.placeholder and 'support' in modal.identity.component.placeholder
    for field, value in ((modal.identity, '555|support'), (modal.action, 'closed'),
                         (modal.reason, 'channel verified deleted'), (modal.evidence, 'AUDIT-7'),
                         (modal.attestation, 'STOPPED')):
        field.component._value = value
    view = components.ControlReconcileView(102, 1)
    assert 'التذاكر' in view.tickets.label
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        await modal.on_submit(i)
        confirmation = i.followup.send.await_args.kwargs['view']
        await confirmation.confirm.callback(i)
        assert 'قُرر حل التذكرة ذريًا' in i.followup.send.await_args.args[0]
        with sqlite3.connect(database) as db:
            assert db.execute("SELECT state FROM ticket_lifecycle WHERE channel_id=555").fetchone() == ('closed',)
            # جدول التدقيق الموسّع لا يقبل ticket_lifecycle — لا يُكتب سجل مزوّر.
            assert db.execute('SELECT count(*) FROM admin_reconciliation_audit').fetchone() == (0,)


@pytest.mark.asyncio
async def test_stuck_ticket_settle_rejects_recent_attempt(database):
    """إصلاح I11: محاولة الإغلاق الأحدث من 15 دقيقة تُرفض فشلًا مغلقًا دون أي تغيير."""
    import time as _time

    fresh = _time.time() - 60
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO ticket_lifecycle (guild_id, channel_id, opener_id, kind, state, "
                   "close_attempted_at) VALUES (1, 777, 200, 'deal', 'closing', ?)", (fresh,))
    components = bot._admin_subsystem.components
    i = interaction(member(102, [42]))
    modal = components.ControlReconcileModal(102, 1, 'ticket_lifecycle')
    for field, value in ((modal.identity, '777|deal'), (modal.action, 'closed'),
                         (modal.reason, 'assumed gone'), (modal.evidence, 'AUDIT-9'),
                         (modal.attestation, 'STOPPED')):
        field.component._value = value
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        await modal.on_submit(i)
        confirmation = i.followup.send.await_args.kwargs['view']
        await confirmation.confirm.callback(i)
        assert 'تسوية التذكرة مرفوضة' in i.followup.send.await_args.args[0]
        with sqlite3.connect(database) as db:
            row = db.execute("SELECT state, closed_at FROM ticket_lifecycle WHERE channel_id=777").fetchone()
            assert row == ('closing', None)
            assert db.execute('SELECT count(*) FROM admin_reconciliation_audit').fetchone() == (0,)


@pytest.mark.asyncio
async def test_pending_list_surfaces_stuck_tickets(database):
    """إصلاح I11: عينة القائمة المحدودة تعرض سجلات التذاكر العالقة (قراءة فقط)."""
    import time as _time

    stale = _time.time() - 3600
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO ticket_lifecycle (guild_id, channel_id, opener_id, kind, state, "
                   "close_attempted_at) VALUES (1, 555, 200, 'appeal', 'closing', ?)", (stale,))
    i = interaction(member(102, [42]))
    view = bot._admin_subsystem.components.ControlReconcileView(102, 1)
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        await view.pending.callback(i)
        text = i.followup.send.await_args.args[0]
        assert '**tickets**' in text
        assert '555\\|appeal — closing' in text
