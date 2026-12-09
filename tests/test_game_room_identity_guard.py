"""Synthetic tests for guarded automatic room identity changes."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_dir = tempfile.TemporaryDirectory(prefix='cb-identity-guard-')
atexit.register(_dir.cleanup)
os.environ['DB_FILE'] = os.path.join(_dir.name, 'test.db')

bot = importlib.import_module('bot')
game_room_reservations = importlib.import_module('game_room_reservations')
room_instances = importlib.import_module('db.room_instances')


class RoomIdentityGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_enabled_guard_checks_identity_and_ledger(self):
        room = {'guild_id': 1, 'channel_id': 2, 'game': 'Valorant'}
        with (patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(game_room_reservations, 'lookup', return_value=('recorded', 'x', 2)) as lookup):
            self.assertTrue(await bot._gr_identity_change_allowed(room, 'valorant'))
            self.assertFalse(await bot._gr_identity_change_allowed(room, 'Minecraft'))
            self.assertFalse(await bot._gr_identity_change_allowed(room, 'Unknown'))
            lookup.assert_called_once()
        for value in (None, ('reserved', 'x', None), ('recorded', 'x', 3), sqlite3.OperationalError('missing')):
            with (patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
                  patch.object(game_room_reservations, 'lookup',
                               side_effect=value if isinstance(value, Exception) else None, return_value=value)):
                self.assertFalse(await bot._gr_identity_change_allowed(room, 'valorant'))

    async def test_disabled_guard_preserves_legacy_behavior(self):
        with (patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', False),
              patch.object(game_room_reservations, 'lookup') as lookup):
            self.assertTrue(await bot._gr_identity_change_allowed({'game': 'Valorant'}, 'Minecraft'))
        lookup.assert_not_called()

    async def test_presence_change_never_edits_or_saves_when_identity_differs(self):
        vc = MagicMock(spec=bot.discord.VoiceChannel)
        vc.id = 2
        vc.edit = AsyncMock()
        after = SimpleNamespace(bot=False, guild=SimpleNamespace(id=1), voice=SimpleNamespace(channel=vc))
        before = SimpleNamespace()
        room = {'guild_id': 1, 'channel_id': 2, 'game': 'Valorant', 'name_pinned': False}
        with (patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(bot, '_gr_row', return_value=room),
              patch.object(bot, '_gr_detect_member_game', side_effect=[('x', 'Valorant'), ('x', 'Minecraft')]),
              patch.object(bot, '_gr_majority_game', return_value=('x', 'Minecraft')),
              patch.object(bot, '_gr_save') as save):
            await bot.game_presence_track(before, after)
        vc.edit.assert_not_awaited()
        save.assert_not_called()
        self.assertEqual(room['game'], 'Valorant')

    async def test_manual_detect_blocks_identity_change_before_discord_edit(self):
        vc = MagicMock(spec=bot.discord.VoiceChannel)
        vc.id = 2
        vc.edit = AsyncMock()
        room = {'guild_id': 1, 'channel_id': 2, 'game': 'Valorant', 'emoji': 'v',
                'mode': 'general', 'name_pinned': False}
        member = SimpleNamespace(id=4)
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1, get_member=lambda _id: member), user=member,
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        view = bot.GameRoomPanelView()
        view.more_menu._values = ['detect_game']
        with (patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(view, '_check_owner', new=AsyncMock(return_value=(vc, room))),
              patch.object(bot, '_gr_can_rename', return_value=(True, 0)),
              patch.object(bot, '_gr_majority_game', return_value=('m', 'Minecraft')),
              patch.object(bot, '_gr_save') as save):
            await view.more_menu.callback(interaction)
        vc.edit.assert_not_awaited()
        save.assert_not_called()
        self.assertEqual(room['game'], 'Valorant')
        self.assertIn('يحتاج مراجعة', interaction.followup.send.await_args.args[0])
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])


class InstanceIdentityGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_instance_rename_does_not_depend_on_known_game_list(self):
        room = {'guild_id': 1, 'channel_id': 2, 'owner_id': 3, 'game': 'A new game'}
        with (patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(room_instances, 'identity_change_status', return_value=True),
              patch.object(game_room_reservations, 'lookup') as lookup):
            self.assertTrue(await bot._gr_identity_change_allowed(room, 'Another new game'))
            lookup.assert_not_called()
        with (patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(room_instances, 'identity_change_status', return_value=False)):
            self.assertFalse(await bot._gr_identity_change_allowed(room, 'Another new game'))

    async def test_instance_schema_failure_fails_closed(self):
        room = {'guild_id': 1, 'channel_id': 2, 'owner_id': 3, 'game': 'Any game'}
        with (patch.object(bot, '_GAME_ROOM_RESERVATIONS_ENABLED', True),
              patch.object(room_instances, 'identity_change_status',
                           side_effect=room_instances.RoomInstanceConflict('missing schema'))):
            self.assertFalse(await bot._gr_identity_change_allowed(room, 'Other game'))
