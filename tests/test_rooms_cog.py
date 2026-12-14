"""Room Cog routing and authorization regressions with Discord doubles only."""
import asyncio
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

import bot
from db.schema import initialize_schema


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
                'GameHubPanelView': {'ghub_create', 'ghub_autodetect', 'ghub_knock',
                                     'ghub_my_rooms', 'ghub_howto'},
                'GameRoomPanelView': {'grp_lock', 'grp_mode', 'grp_call', 'grp_delete', 'grp_more', 'grp_notify_interested'},
                'GameKnockApproveView': {'grk_accept', 'grk_deny'},
                'AdminRoomManagerView': {'arm_create', 'arm_edit', 'arm_delete', 'arm_report'},
                'HangoutHubView': {'hh_my_panel', 'hh_create', 'hh_my_rooms', 'hh_howto'},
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
        user = SimpleNamespace(id=3, mention='user')
        i = interaction(user=user, guild=guild, channel=channel, message=message)
        # إصلاح H11: وضع Solo عند الحد الأقصى (1) لا يتجاوز سقف الوضع أبدًا
        solo_room = {'owner_id': 2, 'permitted_ids': [], 'blocked_ids': [10],
                     'limit_n': 1, 'mode': 'solo', 'locked': True, 'game': 'Valorant'}
        view = bot.GameKnockApproveView()
        with (patch.object(bot, '_gr_row', return_value=solo_room), patch.object(bot, 'staff_level', return_value=0),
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
            assert solo_room['permitted_ids'] == [10] and solo_room['blocked_ids'] == []
            assert solo_room['limit_n'] == 1  # سقف Solo = 1 — لا توسيع
            save.assert_called_once_with(solo_room)
            channel.edit.assert_awaited_once()
            message.edit.assert_awaited_once()
            assert 'الحد الأقصى للوضع ده وصل' in i.followup.send.await_args.args[0]
        # وضع عام تحت السقف: التوسيع +1 فقط مع وجود طلب معلق فعليًا
        general_room = {'owner_id': 2, 'permitted_ids': [], 'blocked_ids': [10],
                        'limit_n': 1, 'mode': 'general', 'locked': True, 'game': 'Valorant'}
        i2 = interaction(user=user, guild=guild, channel=channel, message=message)
        with (patch.object(bot, '_gr_row', return_value=general_room), patch.object(bot, 'staff_level', return_value=0),
              patch.object(bot, '_gr_save') as save,
              patch.object(bot, '_gr_humans', return_value=[object()]),
              patch.object(bot, '_gr_build_overwrites', return_value={}),
              patch.object(bot, '_gr_refresh_panel', new=AsyncMock()),
              patch.object(bot, '_gr_refresh_lfg', new=AsyncMock())):
            await view._handle(i2, True)
            assert general_room['limit_n'] == 2
            save.assert_called_once_with(general_room)
            assert '(تم توسيع السعة تلقائيًا إلى `2`)' in i2.followup.send.await_args.args[0]
    asyncio.run(run())


def test_smart_owner_delete_requires_a_single_use_independent_confirmation():
    async def run():
        room = {"guild_id": 1, "category_id": 10, "owner_id": 1,
                "chat_id": 11, "voice_ids": [12]}
        owner = SimpleNamespace(id=1, display_name="Owner")
        guild = SimpleNamespace(id=1)
        initial = interaction(user=owner, guild=guild)
        panel = bot.SmartOwnerPanelView(10)
        delete = next(item for item in panel.children if item.custom_id == "sro_delete")
        remove = AsyncMock(return_value=True)
        with (patch.object(bot, "_sr_row", return_value=room),
              patch.object(bot, "staff_level", return_value=0),
              patch.object(bot, "delete_smart_room", new=remove)):
            await delete.callback(initial)
            confirm_view = initial.response.send_message.await_args.kwargs["view"]
            assert isinstance(confirm_view, bot.SmartRoomDeleteConfirmView)
            assert "تأكيد مستقل" in initial.response.send_message.await_args.args[0]
            remove.assert_not_awaited()

            intruder = interaction(user=SimpleNamespace(id=2, display_name="Other"), guild=guild)
            await confirm_view.confirm.callback(intruder)
            remove.assert_not_awaited()
            assert "المالك الأصلي" in intruder.response.send_message.await_args.args[0]

            await confirm_view.confirm.callback(initial)
            remove.assert_awaited_once_with(room, reason="حذف يدوي مؤكد بواسطة Owner")
            assert initial.followup.send.await_count == 1
            await confirm_view.confirm.callback(initial)
            assert remove.await_count == 1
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
        with tempfile.TemporaryDirectory(prefix='cb-smart-transfer-') as root:
            db_path = Path(root) / 'rooms.sqlite3'
            with sqlite3.connect(db_path) as db:
                initialize_schema(db, {})
                db.execute(
                    "INSERT INTO smart_rooms "
                    "(guild_id,category_id,chat_id,voice_ids,owner_id,kind,game,created_at) "
                    "VALUES (1,3,4,'[]',1,'game','Valorant',1)"
                )
            room = {'guild_id': 1, 'category_id': 3, 'chat_id': 4, 'owner_id': 1}
            target = SimpleNamespace(id=2, mention='Member')
            chat = SimpleNamespace(send=AsyncMock())
            guild = SimpleNamespace(get_channel=lambda channel_id: chat if channel_id == 4 else None)
            with (patch.object(bot.C, 'DB_FILE', str(db_path)),
                  patch.object(bot, '_sr_save') as save,
                  patch.object(bot, 'sr_update_card', new=AsyncMock()) as refresh):
                await bot._rooms_subsystem.components._sr_transfer(guild, room, target)
            assert room['owner_id'] == 2
            save.assert_called_once_with(room)
            refresh.assert_awaited_once_with(room, force=True)
            chat.send.assert_awaited_once()
            with sqlite3.connect(db_path) as db:
                assert db.execute(
                    'SELECT owner_id FROM smart_rooms WHERE guild_id=1 AND category_id=3'
                ).fetchone() == (2,)
    asyncio.run(run())


def test_game_room_transfer_moves_a_reviewed_legacy_room_and_keeps_its_ledger():
    async def run():
        with tempfile.TemporaryDirectory(prefix='cb-game-transfer-') as root:
            db_path = Path(root) / 'rooms.sqlite3'
            nonce = 'a' * 32
            with sqlite3.connect(db_path) as db:
                initialize_schema(db, {})
                db.execute(
                    "INSERT INTO game_rooms (channel_id,guild_id,owner_id,game,created_at) "
                    "VALUES (101,1,11,'Valorant',1)"
                )
                db.execute("""CREATE TABLE game_room_reservations (
                    guild_id INTEGER, game_id TEXT, state TEXT, attempt_nonce TEXT,
                    channel_id INTEGER, updated_at REAL, PRIMARY KEY (guild_id,game_id))""")
                db.execute("""CREATE TABLE game_room_owner_reservations (
                    guild_id INTEGER, owner_id INTEGER, game_id TEXT, attempt_nonce TEXT,
                    PRIMARY KEY (guild_id,owner_id))""")
                db.execute("""CREATE TABLE game_room_cleanup_attempts (
                    guild_id INTEGER, game_id TEXT, channel_id INTEGER, owner_id INTEGER,
                    reservation_nonce TEXT, attempt_nonce TEXT, state TEXT, updated_at REAL)""")
                db.execute(
                    "INSERT INTO game_room_reservations VALUES (1,'valorant','recorded',?,101,1)",
                    (nonce,),
                )
            with sqlite3.connect(db_path, check_same_thread=False) as db:
                old_owner = SimpleNamespace(id=11)
                target = SimpleNamespace(id=12, bot=False, mention='<@12>')
                channel = MagicMock(spec=discord.VoiceChannel)
                channel.id = 101
                channel.edit = AsyncMock()
                guild = SimpleNamespace(
                    id=1,
                    get_member=lambda user_id: target if user_id == target.id else None,
                    get_channel=lambda channel_id: channel if channel_id == channel.id else None,
                )
                i = interaction(
                    user=old_owner, guild=guild,
                    data={'values': [str(target.id)]})
                view = bot.GameTransferSelectView(channel.id)
                with (patch.object(bot, '_db', db),
                      patch.object(bot.C, 'DB_FILE', str(db_path)),
                      patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
                      patch.object(bot, '_gr_build_overwrites', return_value={}),
                      patch.object(bot, '_gr_refresh_panel', new=AsyncMock()),
                      patch.object(bot, '_gr_refresh_lfg', new=AsyncMock())):
                    await view._pick(i)

            i.followup.send.assert_awaited_once()
            channel.edit.assert_awaited_once()
            with sqlite3.connect(db_path) as db:
                assert db.execute(
                    'SELECT owner_id FROM game_rooms WHERE guild_id=1 AND channel_id=101'
                ).fetchone() == (target.id,)
                assert db.execute(
                    "SELECT state,channel_id,attempt_nonce FROM game_room_reservations "
                    "WHERE guild_id=1 AND game_id='valorant'"
                ).fetchone() == ('recorded', 101, nonce)
                assert db.execute('SELECT COUNT(*) FROM room_instance_intents').fetchone() == (0,)
    asyncio.run(run())


def test_temp_voice_claim_refuses_a_new_owner_who_already_has_a_room():
    async def run():
        with tempfile.TemporaryDirectory(prefix='cb-temp-claim-') as root:
            db_path = Path(root) / 'rooms.sqlite3'
            with sqlite3.connect(db_path) as db:
                initialize_schema(db, {})
                db.execute("INSERT INTO temp_voices VALUES (1,20,11,1)")
                db.execute(
                    "INSERT INTO game_rooms (channel_id,guild_id,owner_id,game,created_at) "
                    "VALUES (30,1,12,'Valorant',1)"
                )
            with sqlite3.connect(db_path, check_same_thread=False) as db:
                channel = MagicMock(spec=discord.VoiceChannel)
                channel.id = 20
                channel.members = []
                member = MagicMock(spec=discord.Member)
                member.id = 12
                member.mention = '<@12>'
                member.voice = SimpleNamespace(channel=channel)
                guild = SimpleNamespace(
                    id=1,
                    get_channel=lambda channel_id: channel if channel_id == channel.id else None,
                    get_member=lambda _user_id: None,
                )
                i = interaction(user=member, guild=guild, channel=channel)
                view = bot.TempVoiceControlView(channel_id=channel.id)
                claim = next(child for child in view.children if child.custom_id == 'tv_claim')
                with (patch.object(bot, '_db', db),
                      patch.object(bot.C, 'DB_FILE', str(db_path)),
                      patch.object(bot, '_tv_sync_overwrites', new=AsyncMock()) as sync):
                    await claim.callback(i)

            sync.assert_not_awaited()
            i.followup.send.assert_awaited_once()
            assert 'لديك غرفة أخرى' in i.followup.send.await_args.args[0]
            with sqlite3.connect(db_path) as db:
                assert db.execute(
                    "SELECT owner_id FROM temp_voices WHERE guild_id=1 AND channel_id=20"
                ).fetchone() == (11,)
    asyncio.run(run())


def test_temp_voice_claim_detects_owner_in_voice_even_when_member_cache_misses():
    async def run():
        with tempfile.TemporaryDirectory(prefix='cb-temp-claim-owner-') as root:
            db_path = Path(root) / 'rooms.sqlite3'
            with sqlite3.connect(db_path) as db:
                initialize_schema(db, {})
                db.execute("INSERT INTO temp_voices VALUES (1,20,11,1)")
            with sqlite3.connect(db_path, check_same_thread=False) as db:
                channel = MagicMock(spec=discord.VoiceChannel)
                channel.id = 20
                channel.members = [SimpleNamespace(id=11)]
                member = MagicMock(spec=discord.Member)
                member.id = 12
                member.voice = SimpleNamespace(channel=channel)
                guild = SimpleNamespace(
                    id=1,
                    get_channel=lambda channel_id: channel if channel_id == channel.id else None,
                    get_member=lambda _user_id: None,
                )
                i = interaction(user=member, guild=guild, channel=channel)
                view = bot.TempVoiceControlView(channel_id=channel.id)
                claim = next(child for child in view.children if child.custom_id == 'tv_claim')
                with (patch.object(bot, '_db', db),
                      patch.object(bot.C, 'DB_FILE', str(db_path)),
                      patch.object(bot, '_tv_sync_overwrites', new=AsyncMock()) as sync):
                    await claim.callback(i)

            i.response.send_message.assert_awaited_once()
            i.response.defer.assert_not_awaited()
            sync.assert_not_awaited()
            with sqlite3.connect(db_path) as db:
                assert db.execute(
                    "SELECT owner_id FROM temp_voices WHERE guild_id=1 AND channel_id=20"
                ).fetchone() == (11,)
    asyncio.run(run())


def test_smart_claim_detects_owner_in_voice_even_when_member_cache_misses():
    async def run():
        owner_id, claimant_id, chat_id, voice_id = 11, 12, 30, 20
        voice = MagicMock(spec=discord.VoiceChannel)
        voice.id = voice_id
        voice.members = [SimpleNamespace(id=owner_id)]
        member = MagicMock(spec=discord.Member)
        member.id = claimant_id
        member.voice = SimpleNamespace(channel=voice)
        guild = SimpleNamespace(get_member=lambda _user_id: None)
        i = interaction(user=member, guild=guild)
        i.channel_id = chat_id
        room = {
            'owner_id': owner_id, 'voice_ids': [voice_id], 'category_id': 40,
            'chat_id': chat_id,
        }
        view = bot.SmartCardView()
        claim = next(child for child in view.children if child.custom_id == 'sr_claim')
        with (patch.object(bot, '_sr_by_chat', return_value=room),
              patch.object(bot, '_sr_voices', return_value=[voice]),
              patch.object(bot, '_sr_transfer', new=AsyncMock()) as transfer):
            await claim.callback(i)

        i.response.send_message.assert_awaited_once()
        i.response.defer.assert_not_awaited()
        transfer.assert_not_awaited()
    asyncio.run(run())
