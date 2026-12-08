"""Conservative Steam and GOG zero-price classifications (US catalog).

These are current price observations, not proof of a permanent license or a
claim deadline. Missing fields fail closed. No store requests are made here.
"""
import re
import unicodedata
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser

import content_validation
import safe_source_fetch

_TRIAL = re.compile(r'\b(demo|trial|free\s+weekend|free\s+to\s+play|playtest|beta|prologue)\b', re.I)
_SLUG = re.compile(r'[a-z0-9]+(?:_[a-z0-9]+)*')
_ID = re.compile(r'[0-9]{1,20}')
_MONEY = re.compile(r'[0-9]{1,10}(?:\.[0-9]{1,2})?')


def _title(value):
    if (not isinstance(value, str) or not 1 <= len(value.strip()) <= 200
            or any(unicodedata.category(ch) in ('Cc', 'Cf') for ch in value) or _TRIAL.search(value)):
        return None
    return ' '.join(value.split())


def _money(value):
    if not isinstance(value, str) or not _MONEY.fullmatch(value):
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def steam_offer(raw, *, now=None):
    """Validate one appdetails response bound to a separately selected app ID."""
    if not isinstance(raw, dict):
        return None
    app_id, data = raw.get('app_id'), raw.get('data')
    try:
        safe_source_fetch.steam_store_app_endpoint(app_id)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get('type') != 'game' or data.get('is_free') is not False:
        return None
    title = _title(data.get('name'))
    description = data.get('short_description')
    price = data.get('price_overview')
    for key in ('detailed_description', 'about_the_game'):
        if key in data and (not isinstance(data[key], str) or _TRIAL.search(data[key])):
            return None
    if (title is None or type(data.get('steam_appid')) is not int or data['steam_appid'] != app_id
            or not isinstance(description, str) or not description.strip() or _TRIAL.search(description)
            or not isinstance(price, dict) or type(price.get('initial')) is not int or price['initial'] <= 0
            or type(price.get('final')) is not int or price['final'] != 0
            or type(price.get('discount_percent')) is not int or price['discount_percent'] != 100):
        return None
    return {'source': 'steam-free', 'external_id': str(app_id), 'title': title,
            'store': 'Steam', 'store_url': f'https://store.steampowered.com/app/{app_id}/',
            'icon_url': 'https://store.steampowered.com/favicon.ico',
            'image_url': f'https://cdn.akamai.steamstatic.com/steam/apps/{app_id}/header.jpg',
            'end_timestamp': None}


def gog_offer(row, *, now=None):
    """Validate one GOG catalog product with explicit USD price data."""
    if not isinstance(row, dict):
        return None
    identity, slug, title = row.get('id'), row.get('slug'), _title(row.get('title'))
    if (not isinstance(identity, str) or not _ID.fullmatch(identity) or not isinstance(slug, str)
            or not _SLUG.fullmatch(slug) or title is None or row.get('productType') != 'game'
            or row.get('productState') != 'default'):
        return None
    for key in ('description', 'shortDescription'):
        if key in row and (not isinstance(row[key], str) or _TRIAL.search(row[key])):
            return None
    tags = row.get('tags')
    if not isinstance(tags, list) or len(tags) > 100:
        return None
    for tag in tags:
        if not isinstance(tag, dict) or not isinstance(tag.get('name'), str) or _TRIAL.search(tag['name']):
            return None
    price = row.get('price')
    if not isinstance(price, dict) or price.get('discount') != '-100%':
        return None
    base, final = price.get('baseMoney'), price.get('finalMoney')
    if not isinstance(base, dict) or not isinstance(final, dict):
        return None
    original, current = _money(base.get('amount')), _money(final.get('amount'))
    if (base.get('currency') != 'USD' or final.get('currency') != 'USD'
            or original is None or original <= 0 or current != 0):
        return None
    image = content_validation._https_url(row.get('coverHorizontal'), {'images.gog-statics.com'})
    if image is None:
        return None
    return {'source': 'gog-free', 'external_id': identity, 'title': title, 'store': 'GOG',
            'store_url': f'https://www.gog.com/en/game/{slug}', 'icon_url': 'https://www.gog.com/favicon.ico',
            'image_url': image, 'end_timestamp': None}


def gog_candidates(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get('products'), list) or len(payload['products']) > 48:
        raise safe_source_fetch.SourceFetchError('Invalid GOG catalog')
    return [row for row in payload['products'] if gog_offer(row) is not None]


class _SteamIds(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids = []

    def handle_starttag(self, tag, attrs):
        if tag != 'a':
            return
        attrs = dict(attrs)
        value = attrs.get('data-ds-appid')
        if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,9}', value):
            app_id = int(value)
            if app_id <= 2**32 - 1 and app_id not in self.ids:
                self.ids.append(app_id)


def steam_search_ids(payload):
    if (not isinstance(payload, dict) or type(payload.get('success')) not in (int, bool) or payload['success'] != 1
            or not isinstance(payload.get('results_html'), str) or len(payload['results_html']) > 512 * 1024):
        raise safe_source_fetch.SourceFetchError('Invalid Steam search response')
    parser = _SteamIds()
    parser.feed(payload['results_html'])
    return parser.ids[:20]
