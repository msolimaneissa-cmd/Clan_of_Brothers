"""Conservative parsing of the official Epic weekly free-games feed.

The endpoint also contains upcoming sales, DLC and permanent F2P products. Only
active, zero-price base-game promotions are accepted; this is an inference from
Epic's weekly giveaway program, not an entitlement check against an account.
Store availability and terms can vary by country and change after the fetch.
"""
import hashlib
import re
import unicodedata
from datetime import UTC, datetime

import content_validation

_ICON = 'https://store.epicgames.com/favicon.ico'
_IMAGE_HOSTS = {'cdn1.epicgames.com', 'cdn2.epicgames.com', 'cdn3.epicgames.com',
                'cdn4.epicgames.com', 'cdn5.epicgames.com', 'cdn6.epicgames.com',
                'cdn7.epicgames.com', 'cdn8.epicgames.com', 'cdn9.epicgames.com',
                'cdn10.epicgames.com', 'cdn11.epicgames.com', 'cdn12.epicgames.com',
                'cdn13.epicgames.com', 'cdn14.epicgames.com', 'cdn15.epicgames.com'}
_SLUG = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
_ID = re.compile(r'[A-Za-z0-9_-]{1,100}')
_TRIAL = re.compile(r'\b(trial|demo|free\s+weekend|free\s+to\s+play|starter\s+edition)\b', re.I)


def _date(value):
    return content_validation._utc_datetime(value)


def parse_offer(row, *, now=None):
    """Parse a single raw feed entry; reject missing, malformed or ambiguous fields."""
    if not isinstance(row, dict):
        return None
    now = datetime.now(UTC) if now is None else now
    if not isinstance(now, datetime) or now.tzinfo is None:
        return None
    now = now.astimezone(UTC)
    identity, namespace, title = row.get('id'), row.get('namespace'), row.get('title')
    if (not isinstance(identity, str) or not _ID.fullmatch(identity)
            or not isinstance(namespace, str) or not _ID.fullmatch(namespace)
            or row.get('status') != 'ACTIVE' or row.get('offerType') != 'BASE_GAME'
            or not isinstance(title, str) or not 1 <= len(title.strip()) <= 200
            or any(unicodedata.category(c) in ('Cc', 'Cf') for c in title)
            or _TRIAL.search(title)):
        return None
    description = row.get('description')
    if not isinstance(description, str) or _TRIAL.search(description):
        return None
    price = row.get('price')
    price = price.get('totalPrice') if isinstance(price, dict) else None
    if (not isinstance(price, dict) or type(price.get('originalPrice')) is not int
            or price['originalPrice'] <= 0 or type(price.get('discountPrice')) is not int
            or price['discountPrice'] != 0):
        return None
    promotions = row.get('promotions')
    groups = promotions.get('promotionalOffers') if isinstance(promotions, dict) else None
    if not isinstance(groups, list) or len(groups) > 10:
        return None
    active = []
    for group in groups:
        entries = group.get('promotionalOffers') if isinstance(group, dict) else None
        if not isinstance(entries, list) or len(entries) > 10:
            return None
        for promo in entries:
            if not isinstance(promo, dict):
                return None
            start, end = _date(promo.get('startDate')), _date(promo.get('endDate'))
            setting = promo.get('discountSetting')
            if (start is None or end is None or start >= end or not isinstance(setting, dict)
                    or setting.get('discountType') != 'PERCENTAGE'
                    or type(setting.get('discountPercentage')) is not int):
                return None
            # Epic expresses the final percentage of the original price, so zero is free.
            if start <= now < end and setting['discountPercentage'] == 0:
                active.append((start, end))
    if len(active) != 1:
        return None
    mappings = row.get('offerMappings')
    if not isinstance(mappings, list) or len(mappings) > 30:
        return None
    slugs = {entry.get('pageSlug') for entry in mappings
             if isinstance(entry, dict) and entry.get('pageType') == 'productHome'
             and isinstance(entry.get('pageSlug'), str) and _SLUG.fullmatch(entry['pageSlug'])}
    if len(slugs) != 1:
        return None
    slug = slugs.pop()
    images = row.get('keyImages')
    if not isinstance(images, list) or len(images) > 40:
        return None
    banners = [content_validation._https_url(image.get('url'), _IMAGE_HOSTS)
               for image in images if isinstance(image, dict) and image.get('type') == 'OfferImageWide']
    banners = [image for image in banners if image]
    if len(set(banners)) != 1:
        return None
    start, end = active[0]
    key = hashlib.sha256(f'{namespace}|{identity}|{start.isoformat()}'.encode()).hexdigest()
    return {'source': 'epic-free', 'external_id': key, 'title': ' '.join(title.split()),
            'ends_at': end.isoformat(), 'end_timestamp': int(end.timestamp()),
            'store_url': f'https://store.epicgames.com/en-US/p/{slug}',
            'client_url': f'com.epicgames.launcher://store/product/{slug}',
            'image_url': banners[0], 'icon_url': _ICON}


def candidates(payload, *, now=None):
    """Extract bounded candidates; reject unexpected response shapes."""
    import safe_source_fetch

    try:
        rows = payload['data']['Catalog']['searchStore']['elements']
    except (KeyError, TypeError):
        raise safe_source_fetch.SourceFetchError('Invalid Epic promotions response') from None
    if not isinstance(rows, list) or len(rows) > 500:
        raise safe_source_fetch.SourceFetchError('Invalid Epic promotions item list')
    result, seen, skipped = [], set(), 0
    for row in rows:
        item = parse_offer(row, now=now)
        if item is None or item['external_id'] in seen:
            skipped += 1
            continue
        seen.add(item['external_id'])
        result.append(row)
    return result, skipped


def verified_offer(row, *, now=None):
    """Fail closed until the specific offer's permanent entitlement is verified.

    A zero-price BASE_GAME in freeGamesPromotions is a useful candidate, but
    the response fields used above do not distinguish every trial or timed
    access grant. Never infer permanence from title or description alone.
    """
    return None
