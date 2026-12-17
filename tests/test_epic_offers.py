"""Offline Epic filtering and card tests; never contact a store or Discord."""
from copy import deepcopy
from datetime import UTC, datetime

import pytest

import content_sync
import epic_offers
from epic_fixture import offer, payload

NOW = datetime(2030, 1, 1, tzinfo=UTC)


def test_active_paid_base_game_is_normalized_and_card_has_expected_fields():
    row = offer()
    row['title'] = 'لعبة @everyone | Game'
    item = epic_offers.parse_offer(row, now=NOW)
    assert item is not None
    embed = content_sync.offer_embed(item, 'marker')
    assert embed.url == 'https://store.epicgames.com/en-US/p/example-game'
    assert embed.thumbnail.url == item['icon_url']
    assert embed.image.url == item['image_url']
    assert f"<t:{item['end_timestamp']}:F>" in embed.description
    assert 'افتح في المتصفح' in embed.description and 'انسخ إلى العميل' in embed.description
    assert item['client_url'] in embed.description
    assert embed.footer.text == 'marker'
    assert 'Free to keep' not in embed.description
    assert '](com.epicgames.launcher:' not in embed.description


@pytest.mark.parametrize('mutate', [
    lambda x: x.update(offerType='ADD_ON'),
    lambda x: x.update(status='INACTIVE'),
    lambda x: x.update(title='A demo'),
    lambda x: x.update(description='Free weekend trial'),
    lambda x: x.update(title='bad\u202etitle'),
    lambda x: x['price']['totalPrice'].update(originalPrice=0),
    lambda x: x['price']['totalPrice'].update(originalPrice=True),
    lambda x: x['price']['totalPrice'].update(discountPrice=1),
    lambda x: x['promotions']['promotionalOffers'][0]['promotionalOffers'][0]['discountSetting'].update(discountPercentage=50),
    lambda x: x['promotions']['promotionalOffers'][0]['promotionalOffers'][0].update(startDate='2031-01-01T00:00:00Z'),
    lambda x: x['promotions']['promotionalOffers'][0]['promotionalOffers'][0].update(endDate='2029-01-01T00:00:00Z'),
    lambda x: x['promotions'].update(promotionalOffers=[]),
    lambda x: x['offerMappings'][0].update(pageSlug='../evil'),
    lambda x: x['keyImages'][0].update(url='https://evil.example/a.jpg'),
    lambda x: x.update(promotions=None),
])
def test_rejects_unconfirmed_or_unsafe_offers(mutate):
    row = offer()
    mutate(row)
    assert epic_offers.parse_offer(row, now=NOW) is None


def test_duplicates_and_unexpected_payload():
    row = offer()
    items, skipped = epic_offers.candidates(payload(row, deepcopy(row), None), now=NOW)
    assert len(items) == 1 and skipped == 2
    import safe_source_fetch
    with pytest.raises(safe_source_fetch.SourceFetchError):
        epic_offers.candidates({'data': {}})


def test_active_window_boundaries():
    row = offer()
    assert epic_offers.parse_offer(row, now=datetime(2020, 1, 1, tzinfo=UTC)) is not None
    assert epic_offers.parse_offer(row, now=datetime(2099, 1, 2, tzinfo=UTC)) is None
