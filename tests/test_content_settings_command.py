"""Test content settings command with mocks and synthetic DB path only."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix='cb-content-cmd-')
atexit.register(_dir.cleanup)
os.environ['DB_FILE'] = os.path.join(_dir.name, 'test.db')

bot = importlib.import_module('bot')
content_game_preferences = importlib.import_module('content_game_preferences')
content_outbox = importlib.import_module('content_outbox')
guild_content_settings = importlib.import_module('guild_content_settings')
safe_source_fetch = importlib.import_module('safe_source_fetch')


class ContentSettingsCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_reads_only_and_never_sends_public_message(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(guild_content_settings, 'read', return_value=(None, 0)) as read,
              patch.object(guild_content_settings, 'configure_disabled') as write):
            await bot.content_settings_cmd.callback(interaction)
        read.assert_called_once()
        write.assert_not_called()
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])
        self.assertFalse(interaction.followup.send.await_args.kwargs['allowed_mentions'].everyone)

    async def test_foreign_channel_is_rejected_before_write(self):
        guild = SimpleNamespace(id=1, get_channel=lambda _id: None)
        channel = SimpleNamespace(id=2, guild=SimpleNamespace(id=99))
        interaction = SimpleNamespace(guild=guild,
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()))
        with patch.object(guild_content_settings, 'configure_disabled') as write:
            await bot.content_settings_cmd.callback(interaction, 'set_channel', channel)
        write.assert_not_called()
        interaction.response.defer.assert_not_awaited()

    async def test_content_preview_only_reports_counts_and_does_not_publish(self):
        interaction = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(safe_source_fetch, 'fetch_epic_promotions', new=AsyncMock(return_value={'data': {'Catalog': {'searchStore': {'elements': []}}}})),
              patch.object(safe_source_fetch, 'fetch_gamerpower', new=AsyncMock(return_value=[])),
              patch.object(safe_source_fetch, 'gamerpower_candidates', new=AsyncMock(return_value=[])),
              patch.object(bot, '_process_free_game_offers', new=AsyncMock()) as publish):
            await bot.content_preview_cmd.callback(interaction)
        publish.assert_not_awaited()
        sent = interaction.followup.send.await_args
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertFalse(sent.kwargs['allowed_mentions'].everyone)
        self.assertIn('لا نشر أو تخزين', sent.args[0])

    async def test_outbox_audit_is_ephemeral_counts_only_and_never_mutates(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        counts = {'reserved': 1, 'unknown': 2, 'sent': 3, 'invalid': 1, 'shared_message': 1}
        with (patch.object(content_outbox, 'audit', return_value=(counts, True)),
              patch.object(content_outbox, 'reserve') as reserve,
              patch.object(content_outbox, 'mark_sent') as record,
              patch.object(bot, '_process_free_game_offers', new=AsyncMock()) as publish):
            await bot.content_audit_cmd.callback(interaction)
        reserve.assert_not_called()
        record.assert_not_called()
        publish.assert_not_awaited()
        sent = interaction.followup.send.await_args
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertFalse(sent.kwargs['allowed_mentions'].everyone)
        self.assertIn('العينة مقطوعة', sent.args[0])
        self.assertIn('لا يعنيان إعادة الإرسال', sent.args[0])

    async def test_outbox_audit_missing_schema_does_not_attempt_recovery(self):
        import sqlite3
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(content_outbox, 'audit', side_effect=sqlite3.OperationalError('missing')),
              patch.object(content_outbox, 'reserve') as reserve):
            await bot.content_audit_cmd.callback(interaction)
        reserve.assert_not_called()
        self.assertIn('غير متاح', interaction.followup.send.await_args.args[0])

    async def test_news_preview_is_ephemeral_and_never_publishes(self):
        # L17: معاينة CS2 أيضًا تمرّ ببوابة اختيار السيرفر قبل أي اتصال بالمصدر.
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        payload = {'appnews': {'appid': 730, 'newsitems': []}}
        with (patch.object(content_game_preferences, 'read', return_value=True),
              patch.object(safe_source_fetch, 'fetch_steam_news', new=AsyncMock(return_value=payload)),
              patch.object(bot, '_process_free_game_offers', new=AsyncMock()) as publish):
            await bot.news_preview_cmd.callback(interaction)
        publish.assert_not_awaited()
        sent = interaction.followup.send.await_args
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertFalse(sent.kwargs['allowed_mentions'].everyone)
        self.assertIn('لا نشر أو تخزين', sent.args[0])

    async def test_news_destination_clear_forces_disabled(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(guild_content_settings, 'read', return_value=(None, 0)),
              patch.object(guild_content_settings, 'configure_disabled') as write):
            await bot.content_settings_cmd.callback(interaction, 'clear_channel', source='steamnews-cs2')
        self.assertEqual(write.call_args.args[-2:], ('steamnews-cs2', None))
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])

    async def test_news_preview_source_failure_does_not_publish(self):
        # L17: بوابة الاختبار تنطبق على CS2؛ فشل المصدر بعد اختيار اللعبة لا ينشر.
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(content_game_preferences, 'read', return_value=True),
              patch.object(safe_source_fetch, 'fetch_steam_news',
                           new=AsyncMock(side_effect=safe_source_fetch.SourceFetchError('synthetic'))),
              patch.object(bot, '_process_free_game_offers', new=AsyncMock()) as publish):
            await bot.news_preview_cmd.callback(interaction)
        publish.assert_not_awaited()
        self.assertIn('لم ننشر شيئًا', interaction.followup.send.await_args.args[0])

    async def test_game_preference_rejects_unknown_without_writes(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with patch.object(content_game_preferences, 'configure') as write:
            await bot.content_game_cmd.callback(interaction, 'unknown', 'select')
        write.assert_not_called()
        interaction.response.send_message.assert_awaited_once()
        self.assertTrue(interaction.response.send_message.await_args.kwargs['ephemeral'])

    async def test_game_preference_save_remains_unconnected_to_publication(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1),
                                      response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(content_game_preferences, 'configure') as write,
              patch.object(content_game_preferences, 'read', return_value=True),
              patch.object(bot, '_process_free_game_offers', new=AsyncMock()) as publish):
            await bot.content_game_cmd.callback(interaction, 'valorant', 'select')
        self.assertEqual(write.call_args.args[-2:], ('valorant', True))
        publish.assert_not_awaited()
        self.assertIn('ولا يفعّل', interaction.followup.send.await_args.args[0])
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])

    async def test_selected_only_news_does_not_fetch_when_unselected_or_unavailable(self):
        import sqlite3
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        for outcome in (False, sqlite3.OperationalError('missing table')):
            with self.subTest(outcome=type(outcome).__name__):
                with (patch.object(content_game_preferences, 'read',
                                   side_effect=outcome if isinstance(outcome, Exception) else None,
                                   return_value=outcome),
                      patch.object(safe_source_fetch, 'fetch_steam_news', new=AsyncMock()) as fetch):
                    await bot.news_preview_cmd.callback(interaction, selected_only=True)
                fetch.assert_not_awaited()
                self.assertIn('لم نتصل بالمصدر', interaction.followup.send.await_args.args[0])

    async def test_selected_only_news_fetches_but_never_publishes(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        payload = {'appnews': {'appid': 730, 'newsitems': []}}
        with (patch.object(content_game_preferences, 'read', return_value=True) as read,
              patch.object(safe_source_fetch, 'fetch_steam_news', new=AsyncMock(return_value=payload)) as fetch,
              patch.object(bot, '_process_free_game_offers', new=AsyncMock()) as publish):
            await bot.news_preview_cmd.callback(interaction, selected_only=True)
        self.assertEqual(read.call_args.args[-2:], (1, 'cs2'))
        fetch.assert_awaited_once()
        publish.assert_not_awaited()
        self.assertIn('لا نشر أو تخزين', interaction.followup.send.await_args.args[0])

    async def test_selected_games_command_is_ephemeral_and_read_only(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(content_game_preferences, 'list_selected', return_value=['cs2', 'valorant']),
              patch.object(content_game_preferences, 'configure') as write):
            await bot.content_games_cmd.callback(interaction)
        write.assert_not_called()
        sent = interaction.followup.send.await_args
        self.assertIn('`cs2`', sent.args[0])
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertFalse(sent.kwargs['allowed_mentions'].everyone)
