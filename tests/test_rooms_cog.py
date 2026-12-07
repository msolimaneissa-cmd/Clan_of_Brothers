"""Room Cog routing and authorization regressions with Discord doubles only."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

import bot


def interaction(*, user, guild, channel=None, data=None, message=None):
    return SimpleNamespace(user=user, guild=guild, channel=channel, data=data, message=message,
                           response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


def test_rooms_cog_registration_and_persistent_ids():
    async def run():
        instance = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        try:
            await instance.add_cog(bot._rooms_subsystem)
            assert instance.get_cog('Rooms') is bot._rooms_subsystem
            bot._rooms_subsystem.register_persistent_views(instance)
            actual = {type(v).__name__: {item.custom_id for item in v.children} for v in instance.persistent_views}
            assert actual == {
                'TempVoiceControlView': {'tv_lock', 'tv_rename', 'tv_limit', 'tv_claim', 'tv_move'},
                'SmartRoomCreateView': {'sr_new'}, 'SmartCardView': {'sr_ctl', 'sr_claim'},
                'GameHubPanelView': {'ghub_create', 'ghub_autodetect', 'ghub_knock'},
                'GameRoomPanelView': {'grp_lock', 'grp_mode', 'grp_call', 'grp_delete', 'grp_more', 'grp_notify_interested'},
                'GameKnockApproveView': {'grk_accept', 'grk_deny'},
                'AdminRoomManagerView': {'arm_create', 'arm_edit', 'arm_delete'},
            }
            assert all(v.is_persistent() and isinstance(v, bot._SafeView) for v in instance.persistent_views)
            assert bot.GameHubPanelView.__module__ == 'cogs.rooms'
            assert bot.game_room_recover_cmd is bot._rooms_subsystem.components.game_room_recover_cmd
            assert not bot._AUTO_ROOM_CLEANUP_ENABLED
            assert not bot._GAME_ROOM_RESERVATIONS_ENABLED
            assert not bot._GAME_ROOM_BACKFILL_ENABLED
        finally:
            await instance.close()
    asyncio.run(run())


def test_knock_approval_checks_owner_then_updates_permissions():
    async def run():
        channel = MagicMock(spec=discord.VoiceChannel)
        channel.id = 1
        channel.edit = AsyncMock()
        target = SimpleNamespace(voice=None)
        guild = SimpleNamespace(get_member=lambda _id: target)
        message = SimpleNamespace(embeds=[discord.Embed().set_footer(text='knock:10')], edit=AsyncMock())
        room = {'owner_id': 2, 'permitted_ids': [], 'blocked_ids': [10],
                'limit_n': 1, 'mode': 'solo', 'locked': True}
        user = SimpleNamespace(id=3, mention='user')
        i = interaction(user=user, guild=guild, channel=channel, message=message)
        view = bot.GameKnockApproveView()
        with (patch.object(bot, '_gr_row', return_value=room), patch.object(bot, 'staff_level', return_value=0),
              patch.object(bot, '_gr_save') as save,
              patch.object(bot, '_gr_humans', return_value=[object()]),
              patch.object(bot, '_gr_build_overwrites', return_value={}),
              patch.object(bot, '_gr_refresh_panel', new=AsyncMock()),
              patch.object(bot, '_gr_refresh_lfg', new=AsyncMock())):
            await view._handle(i, True)
            save.assert_not_called()
            channel.edit.assert_not_awaited()
            user.id = 2
            await view._handle(i, True)
            assert room['permitted_ids'] == [10] and room['blocked_ids'] == []
            assert room['limit_n'] == 2
            save.assert_called_once_with(room)
            channel.edit.assert_awaited_once()
            message.edit.assert_awaited_once()
    asyncio.run(run())


def test_smart_transfer_rechecks_actor_and_target():
    async def run():
        owner = SimpleNamespace(id=1)
        target = SimpleNamespace(id=2, bot=False, display_name='Member')
        guild = SimpleNamespace(get_member=lambda _id: target)
        i = interaction(user=owner, guild=guild, data={'values': ['2']})
        room = {'owner_id': 1}
        view = bot.SmartTransferSelectView(3)
        with (patch.object(bot, '_sr_row', return_value=room), patch.object(bot, 'staff_level', return_value=0),
              patch.object(bot, '_sr_transfer', new=AsyncMock()) as transfer):
            owner.id = 4
            await view._pick(i)
            transfer.assert_not_awaited()
            owner.id = 1
            target.bot = True
            await view._pick(i)
            transfer.assert_not_awaited()
            target.bot = False
            await view._pick(i)
            transfer.assert_awaited_once_with(guild, room, target)
    asyncio.run(run())


def test_smart_transfer_updates_existing_record_and_card():
    async def run():
        room = {'category_id': 3, 'chat_id': 4, 'owner_id': 1}
        target = SimpleNamespace(id=2, mention='Member')
        chat = SimpleNamespace(send=AsyncMock())
        guild = SimpleNamespace(get_channel=lambda channel_id: chat if channel_id == 4 else None)
        with (patch.object(bot, '_sr_save') as save,
              patch.object(bot, 'sr_update_card', new=AsyncMock()) as refresh):
            await bot._rooms_subsystem.components._sr_transfer(guild, room, target)
        assert room['owner_id'] == 2
        save.assert_called_once_with(room)
        refresh.assert_awaited_once_with(room, force=True)
        chat.send.assert_awaited_once()
    asyncio.run(run())
