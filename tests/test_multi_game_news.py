"""Mocked Steam responses and synthetic phase 1–8 preferences; no network."""
import asyncio
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import bot
import content_game_preferences as preferences
import safe_source_fetch as source


@pytest.fixture
def migrated_db(tmp_path):
    path = tmp_path / 'synthetic.sqlite'
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path('migrations').glob('phase*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(migration.read_text())
    return str(path)


def test_allowlisted_games_require_matching_app_ids():
    assert source._news_endpoint('apex-legends').endswith('appid=1172470&count=20&maxlength=1')
    for game in ('anything', '730', 'https://example.test/', None):
        with pytest.raises(ValueError):
            source._news_endpoint(game)
    assert source.summarize_steam_news({'appnews': {'appid': 1172470, 'newsitems': []}},
                                       game_id='apex-legends') == (0, 0)
    with pytest.raises(source.SourceFetchError):
        source.summarize_steam_news({'appnews': {'appid': 730, 'newsitems': []}}, game_id='apex-legends')


def test_non_cs2_preview_requires_selected_guild_and_never_publishes(migrated_db):
    async def run():
        i = SimpleNamespace(guild=SimpleNamespace(id=1),
                            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                            followup=SimpleNamespace(send=AsyncMock()))
        fetch = AsyncMock(return_value={'appnews': {'appid': 1172470, 'newsitems': []}})
        with (patch.object(bot.C, 'DB_FILE', migrated_db), patch.object(source, 'fetch_steam_news', fetch),
              patch.object(bot, '_process_free_game_offers', new=AsyncMock()) as publish):
            await bot.news_preview_cmd.callback(i, game='apex-legends')
            fetch.assert_not_awaited()
            preferences.configure(migrated_db, 2, 'apex-legends', True)
            await bot.news_preview_cmd.callback(i, game='apex-legends')
            fetch.assert_not_awaited()
            preferences.configure(migrated_db, 1, 'apex-legends', True)
            await bot.news_preview_cmd.callback(i, game='apex-legends')
            fetch.assert_awaited_once_with('apex-legends')
            publish.assert_not_awaited()
            assert i.followup.send.await_args.kwargs['ephemeral'] is True
            assert 'apex-legends' in i.followup.send.await_args.args[0]
            await bot.news_preview_cmd.callback(i, game='unsupported')
            assert i.response.send_message.await_args.kwargs['ephemeral'] is True
            fetch.assert_awaited_once()
    asyncio.run(run())


def test_non_cs2_fetch_uses_only_static_endpoint():
    async def run():
        response = MagicMock()
        response.status = 200
        response.headers = {}
        response.content_type = 'application/json'
        response.content_length = None
        async def chunks(_):
            yield b'{"appnews":{"appid":1172470,"newsitems":[]}}'
        response.content.iter_chunked = chunks
        response_cm = MagicMock()
        response_cm.__aenter__ = AsyncMock(return_value=response)
        response_cm.__aexit__ = AsyncMock()
        session = MagicMock()
        session.get.return_value = response_cm
        session_cm = MagicMock()
        session_cm.__aenter__ = AsyncMock(return_value=session)
        session_cm.__aexit__ = AsyncMock()
        resolver = SimpleNamespace(close=AsyncMock())
        with (patch.object(source, 'PublicAddressResolver', return_value=resolver),
              patch.object(source.aiohttp, 'TCPConnector'),
              patch.object(source.aiohttp, 'ClientSession', return_value=session_cm)):
            result = await source.fetch_steam_news('apex-legends')
        assert result['appnews']['appid'] == 1172470
        session.get.assert_called_once_with(source._news_endpoint('apex-legends'), allow_redirects=False)
        resolver.close.assert_awaited_once()
    asyncio.run(run())


def test_news_card_keeps_marker_and_reports_unverified_feed():
    import content_sync
    import content_validation

    raw = {'game_id': 'cs2', 'gid': '123', 'title': 'Patch notes', 'date': 1700000000,
           'url': 'https://store.steampowered.com/news/app/730/view/123',
           'appid': 730, 'is_external_url': False}
    item = content_validation.validate_news(raw, now=1700000001)
    assert item is not None
    marker = content_sync.marker(item['source'], item['external_id'], 'a' * 32)
    card = content_sync.news_embed(item, marker)
    assert card.title == 'Patch notes'
    assert card.url == raw['url']
    assert 'Unverified feed item' in card.description
    assert '<t:1700000000:R>' in card.description
    assert card.footer.text == marker


@pytest.mark.parametrize(('game', 'app'), [('call-of-duty', 1938090), ('gta-v', 271590)])
def test_new_guild_games_use_reviewed_ids_and_reject_mismatched_response(game, app):
    assert source._news_app(game) == app
    assert f'appid={app}&' in source._news_endpoint(game)
    assert source.summarize_steam_news({'appnews': {'appid': app, 'newsitems': []}}, game_id=game) == (0, 0)
    with pytest.raises(source.SourceFetchError):
        source.summarize_steam_news({'appnews': {'appid': 730, 'newsitems': []}}, game_id=game)
