"""Offline tests for explicitly authorized room reference review."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix='cb-room-backfill-cmd-')
atexit.register(_dir.cleanup)
os.environ['DB_FILE'] = os.path.join(_dir.name, 'test.db')

bot = importlib.import_module('bot')
game_room_reservations = importlib.import_module('game_room_reservations')


class FakeVoice:
    def __init__(self, channel_id=2, guild_id=1):
        self.id = channel_id
        self.guild = SimpleNamespace(id=guild_id)
        self.edit = AsyncMock()
        self.delete = AsyncMock()


class FakeMember:
    def __init__(self, member_id):
        self.id = member_id


class RoomBackfillCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.channel = FakeVoice()
        self.guild = SimpleNamespace(id=1, get_channel=lambda _id: self.channel)
        self.identities = [('valorant', 2)]
        self.digest = 'a' * 64
        self.interaction = SimpleNamespace(guild=self.guild, user=FakeMember(9),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))

    async def test_disabled_preview_is_read_only_and_has_no_confirmation(self):
        with (patch.object(bot, '_GAME_ROOM_BACKFILL_ENABLED', False),
              patch.object(game_room_reservations, 'preview_backfill', return_value=(self.identities, self.digest)),
              patch.object(game_room_reservations, 'backfill_reviewed') as write):
            await bot.game_room_prepare_cmd.callback(self.interaction)
        self.assertIsNone(self.interaction.followup.send.await_args.kwargs['view'])
        write.assert_not_called()
        self.channel.edit.assert_not_awaited()
        self.channel.delete.assert_not_awaited()

    async def test_uncached_or_wrong_guild_cannot_be_confirmed(self):
        self.channel.guild.id = 3
        with (patch.object(bot, '_GAME_ROOM_BACKFILL_ENABLED', True),
              patch.object(bot.discord, 'VoiceChannel', FakeVoice),
              patch.object(game_room_reservations, 'preview_backfill', return_value=(self.identities, self.digest))):
            await bot.game_room_prepare_cmd.callback(self.interaction)
        self.assertIsNone(self.interaction.followup.send.await_args.kwargs['view'])

    async def test_permission_is_rechecked_at_click(self):
        view = bot.RoomBackfillConfirmView(1, 9, self.identities, self.digest)
        with (patch.object(bot.discord, 'Member', FakeMember), patch.object(bot, 'staff_level', return_value=3),
              patch.object(bot, '_apply_room_backfill', new=AsyncMock()) as apply):
            await view.approve.callback(self.interaction)
        apply.assert_not_awaited()
        self.interaction.response.send_message.assert_awaited_once()

    async def test_approved_backfill_rechecks_snapshot_and_never_touches_channels(self):
        view = bot.RoomBackfillConfirmView(1, 9, self.identities, self.digest)
        with (patch.object(bot, '_GAME_ROOM_BACKFILL_ENABLED', True),
              patch.object(bot.discord, 'Member', FakeMember), patch.object(bot.discord, 'VoiceChannel', FakeVoice),
              patch.object(bot, 'staff_level', return_value=4),
              patch.object(game_room_reservations, 'preview_backfill', return_value=(self.identities, self.digest)),
              patch.object(game_room_reservations, 'backfill_reviewed', return_value=1) as write):
            await view.approve.callback(self.interaction)
        write.assert_called_once()
        self.channel.edit.assert_not_awaited()
        self.channel.delete.assert_not_awaited()
        self.assertTrue(self.interaction.followup.send.await_args.kwargs['ephemeral'])

    async def test_changed_snapshot_prevents_any_write(self):
        with (patch.object(bot, '_GAME_ROOM_BACKFILL_ENABLED', True),
              patch.object(game_room_reservations, 'preview_backfill', return_value=(self.identities, 'b' * 64)),
              patch.object(game_room_reservations, 'backfill_reviewed') as write,
              self.assertRaises(RuntimeError)):
            await bot._apply_room_backfill(self.guild, self.identities, self.digest)
        write.assert_not_called()

    async def test_approval_disabled_after_preview_still_blocks_confirmation(self):
        view = bot.RoomBackfillConfirmView(1, 9, self.identities, self.digest)
        with (patch.object(bot, '_GAME_ROOM_BACKFILL_ENABLED', False),
              patch.object(bot.discord, 'Member', FakeMember), patch.object(bot, 'staff_level', return_value=4),
              patch.object(game_room_reservations, 'backfill_reviewed') as write):
            await view.approve.callback(self.interaction)
        write.assert_not_called()
        self.assertIn('لم يكتمل', self.interaction.followup.send.await_args.args[0])

    async def test_expanded_list_cannot_be_approved(self):
        long_list = [('valorant', item) for item in range(1, 14)]
        with (patch.object(bot, '_GAME_ROOM_BACKFILL_ENABLED', True),
              patch.object(game_room_reservations, 'preview_backfill', return_value=(long_list, self.digest))):
            await bot.game_room_prepare_cmd.callback(self.interaction)
        self.assertIsNone(self.interaction.followup.send.await_args.kwargs['view'])
        self.assertIn('غير معروضة', self.interaction.followup.send.await_args.args[0])

    async def test_intent_audit_is_ephemeral_counts_only_and_never_repairs(self):
        counts = {'rooms': 3, 'reserved': 1, 'unknown': 2, 'recorded': 1, 'invalid_intents': 0,
                  'unresolved_rooms': 1, 'duplicate_games': 1, 'untracked_rooms': 1, 'stale_recorded': 0,
                  'owner_locks': 1, 'unpaired_pending': 1, 'orphan_owner_locks': 0, 'invalid_owner_locks': 0}
        with (patch.object(game_room_reservations, 'audit_ledger', return_value=(counts, True)),
              patch.object(game_room_reservations, 'backfill_reviewed') as backfill,
              patch.object(game_room_reservations, 'reserve_reviewed') as reserve):
            await bot.game_room_intents_cmd.callback(self.interaction)
        backfill.assert_not_called()
        reserve.assert_not_called()
        sent = self.interaction.followup.send.await_args
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertFalse(sent.kwargs['allowed_mentions'].everyone)
        self.assertIn('العينة مقطوعة', sent.args[0])
        self.assertIn('لا حذف', sent.args[0])

    async def test_intent_audit_missing_schema_never_attempts_repair(self):
        import sqlite3
        with (patch.object(game_room_reservations, 'audit_ledger', side_effect=sqlite3.OperationalError('missing')),
              patch.object(game_room_reservations, 'backfill_reviewed') as backfill):
            await bot.game_room_intents_cmd.callback(self.interaction)
        backfill.assert_not_called()
        self.assertIn('غير متاح', self.interaction.followup.send.await_args.args[0])
