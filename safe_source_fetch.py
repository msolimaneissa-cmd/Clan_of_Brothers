"""Bounded, opt-in read-only fetches from fixed content endpoints.

The guarded publisher may call this module when explicitly enabled. It does not validate store price or publish;
response values remain untrusted. No redirects, proxies, private DNS addresses,
compressed bodies or unbounded reads are allowed. No secrets are accepted.
"""
import asyncio
import ipaddress
import json
import socket

import aiohttp

_HOST = 'www.gamerpower.com'
_ENDPOINT = 'https://www.gamerpower.com/api/giveaways'
_NEWS_HOST = 'api.steampowered.com'
_EPIC_HOST = 'store-site-backend-static.ak.epicgames.com'
_STEAM_STORE_HOST = 'store.steampowered.com'
_STEAM_SEARCH_ENDPOINT = ('https://store.steampowered.com/search/results/?start=0&count=20'
                          '&maxprice=free&specials=1&category1=998&cc=US&l=english&json=1')
_GOG_CATALOG_HOST = 'catalog.gog.com'
_GOG_CATALOG_ENDPOINT = ('https://catalog.gog.com/v1/catalog?limit=48&productType=in%3Agame'
                         '&countryCode=US&locale=en-US&currencyCode=USD&price=between%3A0%2C0')
_EPIC_ENDPOINT = ('https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions'
                  '?locale=en-US&country=US&allowCountries=US')
# Only reviewed game IDs map to fixed public Steam app IDs; arbitrary URLs and
# caller-supplied app IDs are not accepted. Steam aggregates outside sources.
_NEWS_APPS = {'cs2': 730, 'pubg-battlegrounds': 578080,
              'apex-legends': 1172470, 'overwatch-2': 2357570,
              'call-of-duty': 1938090, 'gta-v': 271590}
_NEWS_ENDPOINT = 'https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?appid=730&count=20&maxlength=1'
_NEWS_APP_ID = _NEWS_APPS['cs2']


def news_aliases_for_app(app_id):
    """Existing legacy source keys for a Steam app ID."""
    steam_news_app_endpoint(app_id)
    return tuple(f'steamnews-{game}' for game, app in _NEWS_APPS.items() if app == app_id)


def supported_news_games():
    return frozenset(_NEWS_APPS)


def _news_app(game_id):
    if not isinstance(game_id, str) or game_id not in _NEWS_APPS:
        raise ValueError('Unsupported news game')
    return _NEWS_APPS[game_id]


def _news_endpoint(game_id):
    app_id = _news_app(game_id)
    return f'https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?appid={app_id}&count=20&maxlength=1'

_NEWS_MAX_ITEMS = 20
_MAX_BODY = 512 * 1024
_MAX_ITEMS = 500


class SourceFetchError(RuntimeError):
    """The response or connection failed a conservative policy check."""


def _public_address(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    # IPv4-in-IPv6 representations are rejected even when publicly routable.
    return (address.is_global and not address.is_multicast and not address.is_reserved
            and not address.is_loopback and not address.is_link_local
            and not getattr(address, 'ipv4_mapped', None))


class PublicAddressResolver(aiohttp.abc.AbstractResolver):
    """Only return validated IPs for the exact approved host, pinning the DNS result."""
    def __init__(self, inner=None, *, host=_HOST):
        if host not in (_HOST, _NEWS_HOST, _EPIC_HOST, _STEAM_STORE_HOST, _GOG_CATALOG_HOST):
            raise ValueError('Unapproved source host')
        self._host = host
        self._inner = inner if inner is not None else aiohttp.resolver.DefaultResolver()

    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        if host != self._host or port != 443:
            raise SourceFetchError('Unexpected source hostname or port')
        records = await self._inner.resolve(host, port, family)
        if not records or any(not _public_address(row.get('host', '')) for row in records):
            raise SourceFetchError('Source DNS returned an unsafe address')
        return records

    async def close(self):
        await self._inner.close()


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


async def _read_response(response, *, news=False):
    if response.status != 200:
        # Redirects are not followed, even when they lead back to this host.
        raise SourceFetchError('Source returned unexpected status')
    if (response.headers.get('Content-Encoding', 'identity').casefold() != 'identity'
            or response.content_type != 'application/json'):
        raise SourceFetchError('Unexpected source response type or encoding')
    if response.content_length is not None and response.content_length > _MAX_BODY:
        raise SourceFetchError('Source response too large')
    body = bytearray()
    async for chunk in response.content.iter_chunked(16384):
        body.extend(chunk)
        if len(body) > _MAX_BODY:
            raise SourceFetchError('Source response too large')
    try:
        payload = await asyncio.to_thread(json.loads, body, object_pairs_hook=_unique_json_object)
    except (UnicodeDecodeError, ValueError, RecursionError) as ex:
        raise SourceFetchError('Source returned invalid JSON') from ex
    if news:
        if not isinstance(payload, dict):
            raise SourceFetchError('Invalid news response')
    elif not isinstance(payload, list) or len(payload) > _MAX_ITEMS:
        raise SourceFetchError('Source returned invalid or oversized item list')
    return payload


async def fetch_gamerpower():
    """Fetch one bounded response; not a publishing or scheduling entry point."""
    resolver = PublicAddressResolver()
    connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False, limit=2)
    timeout = aiohttp.ClientTimeout(total=15, connect=5, sock_read=8)
    try:
        async with (aiohttp.ClientSession(
            connector=connector, timeout=timeout, trust_env=False, auto_decompress=False,
            headers={'Accept': 'application/json', 'Accept-Encoding': 'identity'},
        ) as session, session.get(_ENDPOINT, allow_redirects=False) as response):
            return await _read_response(response)
    finally:
        # A caller-created resolver is not owned by TCPConnector in all versions.
        await resolver.close()


async def fetch_epic_promotions():
    """Fetch a fixed official Epic endpoint; raw data is not proof of entitlement.

    Country and locale are fixed; availability may differ. The publisher uses
    price and promotion criteria, not proof of a permanent entitlement.
    """
    resolver = PublicAddressResolver(host=_EPIC_HOST)
    connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False, limit=2)
    timeout = aiohttp.ClientTimeout(total=15, connect=5, sock_read=8)
    try:
        async with (aiohttp.ClientSession(
            connector=connector, timeout=timeout, trust_env=False, auto_decompress=False,
            headers={'Accept': 'application/json', 'Accept-Encoding': 'identity'},
        ) as session, session.get(_EPIC_ENDPOINT, allow_redirects=False) as response):
            return await _read_response(response, news=True)
    finally:
        await resolver.close()


def steam_news_app_endpoint(app_id):
    """Construct a fixed-origin news URL from an integer Steam App ID only."""
    if type(app_id) is not int or not 1 <= app_id <= 2**32 - 1:
        raise ValueError('Invalid Steam app ID')
    return (f'https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/'
            f'?appid={app_id}&count=20&maxlength=1')


async def fetch_steam_news_app(app_id):
    """Fetch a bounded feed by numeric ID, without accepting caller URLs.

    The caller must authorize and select the ID and validate matching response
    identity. This low-level fetch does not itself publish or enable a source.
    """
    endpoint = steam_news_app_endpoint(app_id)
    resolver = PublicAddressResolver(host=_NEWS_HOST)
    connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False, limit=2)
    timeout = aiohttp.ClientTimeout(total=15, connect=5, sock_read=8)
    try:
        async with (aiohttp.ClientSession(
            connector=connector, timeout=timeout, trust_env=False, auto_decompress=False,
            headers={'Accept': 'application/json', 'Accept-Encoding': 'identity'},
        ) as session, session.get(endpoint, allow_redirects=False) as response):
            return await _read_response(response, news=True)
    finally:
        await resolver.close()


async def fetch_steam_news(game_id="cs2"):
    """Fetch an existing allowlisted game; dynamic settings are not wired yet."""
    return await fetch_steam_news_app(_news_app(game_id))


def steam_store_app_endpoint(app_id):
    """Fixed official store app-details URL; rejects all nonnumeric input."""
    steam_news_app_endpoint(app_id)
    return f'https://store.steampowered.com/api/appdetails?appids={app_id}&cc=US&l=english'


async def _fetch_store_object(host, endpoint):
    """Bounded untrusted JSON fetch; no independent promotion verification."""
    resolver = PublicAddressResolver(host=host)
    connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False, limit=2)
    timeout = aiohttp.ClientTimeout(total=15, connect=5, sock_read=8)
    try:
        async with (aiohttp.ClientSession(
            connector=connector, timeout=timeout, trust_env=False, auto_decompress=False,
            headers={'Accept': 'application/json', 'Accept-Encoding': 'identity'},
        ) as session, session.get(endpoint, allow_redirects=False) as response):
            return await _read_response(response, news=True)
    finally:
        await resolver.close()


async def fetch_steam_free_search():
    """Fetch one bounded Steam specials page; its IDs require app detail checks."""
    return await _fetch_store_object(_STEAM_STORE_HOST, _STEAM_SEARCH_ENDPOINT)


async def fetch_steam_store_app(app_id):
    """Price data alone cannot distinguish permanent offers from temporary access."""
    return await _fetch_store_object(_STEAM_STORE_HOST, steam_store_app_endpoint(app_id))


async def fetch_gog_free_catalog():
    """Fetch one bounded catalog page; this is not proof of a temporary giveaway."""
    return await _fetch_store_object(_GOG_CATALOG_HOST, _GOG_CATALOG_ENDPOINT)


def news_candidates(payload, *, game_id="cs2", now=None):
    """Return validated minimal news candidates and skipped count, never article bodies."""
    import time

    import content_validation

    app_id = _news_app(game_id)
    if not isinstance(payload, dict) or not isinstance(payload.get('appnews'), dict):
        raise SourceFetchError('Invalid news response')
    data = payload['appnews']
    items = data.get('newsitems')
    if (type(data.get('appid')) is not int or data.get('appid') != app_id
            or not isinstance(items, list) or len(items) > _NEWS_MAX_ITEMS):
        raise SourceFetchError('Unexpected game or news item count')
    reference = time.time() if now is None else now
    if (not isinstance(reference, (int, float)) or isinstance(reference, bool)
            or not 0 < reference < 2**40):
        raise ValueError('Invalid reference time')
    candidates, seen, skipped = [], set(), 0
    for row in items:
        raw = {**row, 'game_id': game_id} if isinstance(row, dict) else None
        normalized = content_validation.validate_news(raw, now=reference)
        if normalized is None or normalized['external_id'] in seen:
            skipped += 1
            continue
        seen.add(normalized['external_id'])
        candidates.append(raw)
    return candidates, skipped


def dynamic_news_candidates(payload, *, app_id, name, now=None):
    """Validate identity and bounded candidate items for a configured Steam app."""
    import time
    import content_validation
    import dynamic_news_games

    dynamic_news_games._key(1, app_id)
    if dynamic_news_games._name(name) != name:
        raise ValueError('Invalid game name')
    if not isinstance(payload, dict) or not isinstance(payload.get('appnews'), dict):
        raise SourceFetchError('Invalid news response')
    data = payload['appnews']
    rows = data.get('newsitems')
    if type(data.get('appid')) is not int or data['appid'] != app_id or not isinstance(rows, list) or len(rows) > _NEWS_MAX_ITEMS:
        raise SourceFetchError('Unexpected app ID or news item count')
    reference = time.time() if now is None else now
    candidates, seen, skipped = [], set(), 0
    for row in rows:
        raw = {**row, 'dynamic_app_id': app_id, 'dynamic_game_name': name} if isinstance(row, dict) else None
        item = content_validation.validate_dynamic_news(raw, now=reference)
        if item is None or item['external_id'] in seen:
            skipped += 1
            continue
        seen.add(item['external_id'])
        candidates.append(raw)
    return candidates, skipped


def summarize_steam_news(payload, *, game_id="cs2", now=None):
    """Count preliminary candidates without returning article content."""
    candidates, skipped = news_candidates(payload, game_id=game_id, now=now)
    return len(candidates), skipped


def summarize_candidates(payload, *, now=None):
    """Count strictly classifiable items; results are not independently verified.

    Unknown expiry, non-game offers or absent direct store links are rejected.
    Nothing is written, sent, or passed to the outbox.
    """
    import content_validation

    if not isinstance(payload, list) or len(payload) > _MAX_ITEMS:
        raise SourceFetchError('Invalid source item list')
    candidates = skipped = 0
    seen = set()
    for raw in payload:
        if not isinstance(raw, dict):
            skipped += 1
            continue
        raw_id = raw.get('id')
        identity = str(raw_id) if isinstance(raw_id, int) and not isinstance(raw_id, bool) else raw_id
        kind = 'game_giveaway' if str(raw.get('type', '')).strip().casefold() == 'game' else 'other'
        status = str(raw.get('status', '')).strip().casefold()
        item = {'source': 'gamerpower', 'external_id': identity, 'title': raw.get('title'),
                'kind': kind, 'status': status, 'ends_at': raw.get('end_date'),
                'source_url': raw.get('gamerpower_url'), 'store_url': raw.get('store_url')}
        candidate = content_validation.validate_offer(item, now=now)
        if candidate is None or candidate['external_id'] in seen:
            skipped += 1
            continue
        seen.add(candidate['external_id'])
        candidates += 1
    return candidates, skipped
