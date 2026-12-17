"""Synthetic store responses and Discord only, no network or production DB."""
import asyncio
import unicodedata
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import pytest

import content_outbox
import content_publisher
import content_sync
import guild_content_settings
import safe_source_fetch
import store_offers
from test_content_publisher import FakeChannel, migrated_db  # noqa: F401 - pytest fixture


def steam():
    return {'app_id': 123, 'data': {'type': 'game', 'is_free': False, 'steam_appid': 123,
            'name': 'Synthetic game', 'short_description': 'A game.',
            'price_overview': {'initial': 1000, 'final': 0, 'discount_percent': 100}}}


def gog():
    return {'id': '123', 'slug': 'synthetic_game', 'title': 'Synthetic game', 'productType': 'game',
            'productState': 'default', 'tags': [],
            'coverHorizontal': 'https://images.gog-statics.com/image.jpg',
            'price': {'discount': '-100%', 'baseMoney': {'amount': '10.00', 'currency': 'USD'},
                      'finalMoney': {'amount': '0.00', 'currency': 'USD'}}}


@pytest.mark.parametrize(('factory', 'parser', 'source'), [(steam, store_offers.steam_offer, 'steam-free'),
                                                              (gog, store_offers.gog_offer, 'gog-free')])
def test_valid_offer_card_is_truthful_with_clickable_https(factory, parser, source):
    item = parser(factory())
    assert item is not None and item['source'] == source
    card = content_sync.offer_embed(item, 'marker')
    description = ''.join(c for c in card.description if unicodedata.category(c) != 'Cf')
    assert 'خصم 100%' in description and 'موعد الانتهاء غير معروف' in description
    assert 'Free to keep' not in description and '](' + item['store_url'] + ')' in description
    assert card.url.startswith('https://') and card.image.url == item['image_url']
    assert card.footer.text == 'marker'


@pytest.mark.parametrize('mutate', [
    lambda x: x['data'].update(type='demo'),
    lambda x: x['data'].update(is_free=True),
    lambda x: x['data'].update(short_description='Free weekend trial'),
    lambda x: x['data'].update(detailed_description='This is a demo'),
    lambda x: x['data']['price_overview'].update(initial=0),
    lambda x: x['data']['price_overview'].update(final=1),
    lambda x: x['data']['price_overview'].update(discount_percent=99),
    lambda x: x['data'].update(steam_appid=999),
])
def test_steam_rejections(mutate):
    value = steam()
    mutate(value)
    assert store_offers.steam_offer(value) is None


@pytest.mark.parametrize('mutate', [
    lambda x: x.update(productType='dlc'),
    lambda x: x.update(title='Game Demo'),
    lambda x: x.update(tags=[{'name': 'Trial'}]),
    lambda x: x['price']['baseMoney'].update(amount='0.00'),
    lambda x: x['price']['finalMoney'].update(amount='1.00'),
    lambda x: x['price'].update(discount='-99%'),
    lambda x: x.update(coverHorizontal='https://evil.example/image.jpg'),
    lambda x: x.update(slug='../evil'),
])
def test_gog_rejections(mutate):
    value = gog()
    mutate(value)
    assert store_offers.gog_offer(value) is None


def test_steam_search_bounds_and_no_injection():
    payload = {'success': 1, 'results_html': '<a data-ds-appid="123"></a><a data-ds-appid="123"></a>'
               '<a data-ds-appid="1,2"></a><a data-ds-appid="4294967296"></a>'}
    assert store_offers.steam_search_ids(payload) == [123]
    with pytest.raises(safe_source_fetch.SourceFetchError):
        store_offers.steam_search_ids({'success': True, 'results_html': 'x' * (512 * 1024 + 1)})


@pytest.mark.parametrize('source', ['steam-free', 'gog-free'])
def test_publisher_opt_in_send_update_and_unknown_suppression(request, source):
    db_path = request.getfixturevalue("migrated_db")
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        guild_content_settings.configure_disabled(db_path, 1, source, 2)
        search = AsyncMock(return_value={'success': 1, 'results_html': '<a data-ds-appid="123"></a>'})
        detail = AsyncMock(return_value={'123': {'success': True, 'data': steam()['data']}})
        catalog = AsyncMock(return_value={'products': [gog()]})
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(safe_source_fetch, 'fetch_steam_free_search', search),
              patch.object(safe_source_fetch, 'fetch_steam_store_app', detail),
              patch.object(safe_source_fetch, 'fetch_gog_free_catalog', catalog)):
            await content_publisher.publish_guild(db_path, guild, 7, enabled=lambda: True)
            assert not search.await_count and not catalog.await_count
            guild_content_settings.set_enabled(db_path, 1, source, 2, True)
            await content_publisher.publish_guild(db_path, guild, 7, enabled=lambda: False)
            assert not search.await_count and not catalog.await_count
            await content_publisher.publish_guild(db_path, guild, 7, enabled=lambda: True)
            await content_publisher.publish_guild(db_path, guild, 7, enabled=lambda: True)
            channel.send.assert_awaited_once()
            # M17: المحتوى متطابق في الدورة الثانية؛ يُتحقّق بالجلب دون إعادة تعديل.
            next(iter(channel.messages.values())).edit.assert_not_awaited()
            assert content_outbox.get(db_path, 1, source, '123')[1] == 'sent'
            assert channel.send.await_args.kwargs['allowed_mentions'].to_dict()['parse'] == []
    asyncio.run(run())


def test_copy_rejection_unchanged():
    row = gog()
    other = deepcopy(row)
    assert store_offers.gog_offer(row) == store_offers.gog_offer(other)


@pytest.mark.parametrize('source', ['steam-free', 'gog-free'])
def test_uncertain_send_is_not_retried(request, source):
    db_path = request.getfixturevalue('migrated_db')

    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        channel.send.side_effect = TimeoutError('ambiguous')
        guild_content_settings.configure_disabled(db_path, 1, source, 2)
        guild_content_settings.set_enabled(db_path, 1, source, 2, True)
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(safe_source_fetch, 'fetch_steam_free_search', AsyncMock(return_value={
                  'success': 1, 'results_html': '<a data-ds-appid="123"></a>'})),
              patch.object(safe_source_fetch, 'fetch_steam_store_app', AsyncMock(return_value={
                  '123': {'success': True, 'data': steam()['data']}})),
              patch.object(safe_source_fetch, 'fetch_gog_free_catalog', AsyncMock(return_value={'products': [gog()]}))):
            await content_publisher.publish_guild(db_path, guild, 7, enabled=lambda: True)
            assert content_outbox.get(db_path, 1, source, '123')[1] == 'unknown'
            await content_publisher.publish_guild(db_path, guild, 7, enabled=lambda: True)
            channel.send.assert_awaited_once()
    asyncio.run(run())
