"""Offline Cog integration: mocked Discord/HTTP and synthetic SQLite only."""
import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands

import bot
import content_outbox
import content_sync
import content_validation
import safe_source_fetch


def interaction(guild=None):
    return SimpleNamespace(guild=guild, response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


def test_cog_registration_and_compatibility():
    async def run():
        instance = commands.Bot(command_prefix='!', intents=discord.Intents.none())
        try:
            await instance.add_cog(bot._streamers_subsystem)
            await instance.add_cog(bot._content_subsystem)
            assert instance.get_cog('Streamers') is bot._streamers_subsystem
            assert instance.get_cog('Content') is bot._content_subsystem
            assert bot._stream_decide is bot._streamers_subsystem.components._stream_decide
            assert bot._fetch_free_game_offers is bot._content_subsystem.components._fetch_free_game_offers
            assert bot.streamer_audit_cmd is bot._streamers_subsystem.components.streamer_audit_cmd
            assert bot.creator_dashboard_cmd is bot._streamers_subsystem.components.creator_dashboard_cmd
            assert bot.creators_cmd is bot._streamers_subsystem.components.creators_cmd
            assert bot.streamer_admin_cmd is bot._streamers_subsystem.components.streamer_admin_cmd
            assert bot.creator_dashboard_cmd.callback.__module__ == 'cogs.streamers'
            assert bot.creators_cmd.callback.__module__ == 'cogs.streamers'
            assert bot.content_preview_cmd is bot._content_subsystem.components.content_preview_cmd
            assert bot._StreamerGoLiveSelect.__module__ == 'cogs.streamers'
            assert not bot._LEGACY_FREE_GAME_PUBLISH_ENABLED
            assert content_sync.content_validation is content_validation
        finally:
            await instance.close()
    asyncio.run(run())


def test_streamer_selection_rechecks_registration_and_owner():
    async def run():
        view = bot.StreamerGoLiveView(1, {'youtube': '@sample'})
        select = view.children[0]
        assert select.custom_id == 'streamer_go_live_platform_select'
        i = interaction(guild=object())
        i.guild_id = 3
        i.user = SimpleNamespace(id=2)
        with patch.object(bot, '_is_registered_streamer') as registered:
            await select.callback(i)
            registered.assert_not_called()
        i.user.id = 1
        with patch.object(bot, '_is_registered_streamer', return_value=False) as registered:
            await select.callback(i)
            registered.assert_called_once_with(3, 1)
        assert i.response.send_message.await_count == 2
    asyncio.run(run())


def test_stream_decisions_and_unready_channel_do_not_post():
    async def run():
        decide = bot._streamers_subsystem.components._stream_decide
        assert decide(False, None, {'live': True}, 'twitch') == ['live_on']
        assert decide(True, 'old', {'live': False, 'video_id': 'new'}, 'youtube') == ['live_off', 'video']
        guild = SimpleNamespace(id=1, get_channel=MagicMock())
        with patch.object(bot, '_streamer_channel_id', return_value=None):
            assert not await bot._streamers_subsystem.components._post_live(guild, 2, None, 'twitch', {})
        guild.get_channel.assert_not_called()
    asyncio.run(run())


def test_preview_uses_safe_fetch_and_validation_without_publication():
    async def run():
        source = safe_source_fetch
        from epic_fixture import offer, payload as epic_payload
        valid = offer()
        invalid = offer()
        invalid['price']['totalPrice']['discountPrice'] = 500
        payload = json.dumps(epic_payload(valid, invalid)).encode()
        async def chunks(_size):
            yield payload
        response = SimpleNamespace(status=200, headers={}, content_type='application/json',
                                   content_length=len(payload), content=SimpleNamespace(iter_chunked=chunks))
        response_context = MagicMock()
        response_context.__aenter__ = AsyncMock(return_value=response)
        response_context.__aexit__ = AsyncMock()
        session = MagicMock()
        session.get.return_value = response_context
        session_context = MagicMock()
        session_context.__aenter__ = AsyncMock(return_value=session)
        session_context.__aexit__ = AsyncMock()
        resolver = SimpleNamespace(close=AsyncMock())
        i = interaction()
        with (patch.object(source, 'PublicAddressResolver', return_value=resolver),
              patch.object(source.aiohttp, 'TCPConnector') as connector,
              patch.object(source.aiohttp, 'ClientSession', return_value=session_context) as factory,
              patch.object(source, 'fetch_gamerpower', new=AsyncMock(return_value=[])),
              patch.object(bot, '_process_free_game_offers', new=AsyncMock()) as publisher,
              patch('epic_offers.parse_offer', wraps=__import__('epic_offers').parse_offer) as validate):
            await bot._content_subsystem.components.content_preview_cmd.callback(i)
        session.get.assert_called_once_with(source._EPIC_ENDPOINT, allow_redirects=False)
        assert not factory.call_args.kwargs['trust_env'] and not factory.call_args.kwargs['auto_decompress']
        assert not connector.call_args.kwargs['use_dns_cache']
        assert validate.call_count == 2
        publisher.assert_not_awaited()
        assert 'مرشحًا صالح الرابط والانتهاء' in i.followup.send.await_args.args[0]
        resolver.close.assert_awaited_once()
    asyncio.run(run())


def test_outbox_audit_reads_unknown_without_retry(tmp_path):
    async def run():
        path = str(tmp_path / 'synthetic.sqlite')
        with sqlite3.connect(path) as conn:
            conn.executescript(Path('migrations/phase3_content_outbox.sql').read_text())
        nonce = content_outbox.reserve(path, 1, 'gamerpower', 'offer', 2)
        content_outbox.mark_unknown(path, 1, 'gamerpower', 'offer', nonce)
        i = interaction(SimpleNamespace(id=1))
        with (patch.object(bot.C, 'DB_FILE', path),
              patch.object(bot, '_process_free_game_offers', new=AsyncMock()) as publish):
            await bot._content_subsystem.components.content_audit_cmd.callback(i)
        publish.assert_not_awaited()
        assert content_outbox.get(path, 1, 'gamerpower', 'offer')[1] == 'unknown'
        with pytest.raises(content_outbox.OutboxConflict):
            content_outbox.reserve(path, 1, 'gamerpower', 'offer', 2)
        assert i.followup.send.await_args.kwargs['ephemeral']
    asyncio.run(run())


def test_preview_rejects_redirect_without_fallback():
    async def run():
        source = safe_source_fetch
        response = SimpleNamespace(status=302, headers={'Location': 'https://example.invalid/'},
                                   content_type='application/json', content_length=0)
        response_context = MagicMock()
        response_context.__aenter__ = AsyncMock(return_value=response)
        response_context.__aexit__ = AsyncMock()
        session = MagicMock()
        session.get.return_value = response_context
        session_context = MagicMock()
        session_context.__aenter__ = AsyncMock(return_value=session)
        session_context.__aexit__ = AsyncMock()
        resolver = SimpleNamespace(close=AsyncMock())
        i = interaction()
        with (patch.object(source, 'PublicAddressResolver', return_value=resolver),
              patch.object(source.aiohttp, 'TCPConnector'),
              patch.object(source.aiohttp, 'ClientSession', return_value=session_context),
              patch.object(source, 'fetch_gamerpower', new=AsyncMock(return_value=[])),
              patch.object(bot, '_fetch_free_game_offers', new=AsyncMock()) as legacy):
            await bot._content_subsystem.components.content_preview_cmd.callback(i)
        session.get.assert_called_once_with(source._EPIC_ENDPOINT, allow_redirects=False)
        legacy.assert_not_awaited()
        assert 'تعذّر فحص المصادر بأمان' in i.followup.send.await_args.args[0]
    asyncio.run(run())


def test_legacy_publisher_stays_disabled_without_io():
    async def run():
        channel = SimpleNamespace(send=AsyncMock())
        with (patch.object(bot, '_fetch_free_game_offers', new=AsyncMock()) as fetch,
              pytest.raises(RuntimeError, match='للمراجعة')):
            await bot._content_subsystem.components._process_free_game_offers(object(), channel, [])
        fetch.assert_not_awaited()
        channel.send.assert_not_awaited()
    asyncio.run(run())
