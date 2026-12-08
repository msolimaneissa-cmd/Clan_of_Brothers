"""Bounded, opt-in read-only fetches from fixed content endpoints.

The guarded publisher may call this module when explicitly enabled. It does not validate store price or publish;
response values remain untrusted. No redirects, proxies, private DNS addresses,
compressed bodies or unbounded reads are allowed. No secrets are accepted.
"""
import asyncio
import ipaddress
import json
import re
import socket
from datetime import UTC, datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urljoin, urlsplit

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
            if response.status == 201:
                return []
            return await _read_response(response)
    finally:
        # A caller-created resolver is not owned by TCPConnector in all versions.
        await resolver.close()


_MAX_GAMERPOWER_HTML = 200 * 1024
_MAX_GAMERPOWER_RESOLVES = 25


def _gamerpower_url(value):
    """Allow only a bounded HTTPS URL on the exact host pinned by the resolver."""
    if (not isinstance(value, str) or not value or len(value) > 2048
            or value != value.strip() or any(ord(ch) < 33 or ord(ch) == 127 for ch in value)):
        return None
    try:
        parts = urlsplit(value)
        if (parts.scheme.lower() != 'https' or parts.hostname != _HOST
                or parts.username is not None or parts.password is not None
                or parts.port not in (None, 443) or not parts.path.startswith('/')
                or parts.fragment or '\\' in value):
            return None
    except ValueError:
        return None
    return parts.geturl()


class _GamerPowerLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag != 'a' or len(self.links) >= 100:
            return
        value = dict(attrs).get('href')
        if isinstance(value, str) and value:
            self.links.append(value)


async def _read_gamerpower_html(response):
    if (response.status != 200 or response.content_type not in ('text/html', 'application/xhtml+xml')
            or response.headers.get('Content-Encoding', 'identity').casefold() != 'identity'
            or (response.content_length is not None and response.content_length > _MAX_GAMERPOWER_HTML)):
        return None
    body = bytearray()
    async for chunk in response.content.iter_chunked(8192):
        body.extend(chunk)
        if len(body) > _MAX_GAMERPOWER_HTML:
            return None
    return bytes(body).decode('utf-8', errors='replace')


async def _resolve_gamerpower_store_url(session, value):
    """Inspect only GamerPower redirects/pages; never request a third-party URL."""
    import content_validation

    current = _gamerpower_url(value)
    if current is None:
        return content_validation.storefront_url(value)
    try:
        for _key, candidate in parse_qsl(urlsplit(current).query, max_num_fields=30):
            direct = content_validation.storefront_url(candidate)
            if direct is not None:
                return direct
    except ValueError:
        return None
    for _ in range(5):
        async with session.get(current, allow_redirects=False) as response:
            if response.status in (301, 302, 303, 307, 308):
                location = response.headers.get('Location')
                if not isinstance(location, str) or not location or len(location) > 2048:
                    return None
                target = urljoin(current, location)
                store = content_validation.storefront_url(target)
                if store is not None:
                    return store
                next_url = _gamerpower_url(target)
                if next_url is None or next_url == current:
                    return None
                current = next_url
                continue
            if response.status != 200:
                return None
            html = await _read_gamerpower_html(response)
            if html is None:
                return None
            parser = _GamerPowerLinks()
            parser.feed(html)
            candidates = parser.links + re.findall(r'''https?://[^\s<>\"'`]+''', html, flags=re.IGNORECASE)
            next_url = None
            for candidate in candidates:
                target = urljoin(current, candidate.strip().rstrip('.,;:!?)]}'))
                store = content_validation.storefront_url(target)
                if store is not None:
                    return store
                same_host = _gamerpower_url(target)
                if same_host is not None and same_host != current:
                    next_url = same_host
                    break
            if next_url is None:
                return None
            current = next_url
    return None


async def resolve_gamerpower_store_url(value):
    """Resolve a direct store link through at most five pinned GamerPower hops."""
    import content_validation

    direct = content_validation.storefront_url(value)
    if direct is not None:
        return direct
    current = _gamerpower_url(value)
    if current is None:
        return None
    resolver = PublicAddressResolver(host=_HOST)
    connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False, limit=2)
    timeout = aiohttp.ClientTimeout(total=12, connect=5, sock_read=8)
    try:
        async with aiohttp.ClientSession(
            connector=connector, timeout=timeout, trust_env=False, auto_decompress=False,
            headers={'Accept': 'text/html,application/xhtml+xml', 'Accept-Encoding': 'identity'},
        ) as session:
            return await _resolve_gamerpower_store_url(session, current)
    finally:
        await resolver.close()


def _gamerpower_published_at(raw):
    value = raw.get('published_date') if isinstance(raw, dict) else None
    if not isinstance(value, str):
        return 0.0
    try:
        parsed = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        return parsed.timestamp() if parsed.tzinfo is not None else 0.0
    except (ValueError, OverflowError):
        return 0.0


_NON_CLAIMABLE_GIVEAWAY = re.compile(
    r"\bfree[- ]to[- ]play\b|\btrial\b|\bdemo\b|\bDLC\b|\bdownloadable content\b|"
    r"\badd[- ]on\b|\bexpansion(?: pack)?\b|\bin[- ]game\s+(?:loot|items?|currency|content|"
    r"cosmetics?|skins?)\b|\b(?:loot|cosmetic|skin|currency)\s+(?:drop|pack|bundle|items?)\b|"
    r"\bfree\s+(?:loot|cosmetics?|skins?|items?|currency)\b",
    flags=re.IGNORECASE,
)


def _gamerpower_is_non_claimable(raw):
    details = ' '.join(raw.get(key, '') for key in ('title', 'description', 'instructions')
                       if isinstance(raw.get(key, ''), str))
    return bool(_NON_CLAIMABLE_GIVEAWAY.search(details)
                or (re.search(r'\bfree\b', details, flags=re.IGNORECASE)
                    and re.search(r'\bweekend\b', details, flags=re.IGNORECASE)))


async def gamerpower_candidates(payload, *, now=None):
    """Return strictly classifiable active game giveaways with canonical store URLs.

    At most 25 indirect links are resolved, five concurrently, and requests stay
    on the pinned GamerPower host. The result is preliminary source validation,
    not independent proof of current price, entitlement, or regional availability.
    """
    import content_validation

    if not isinstance(payload, list) or len(payload) > _MAX_ITEMS:
        raise SourceFetchError('Invalid GamerPower response')
    reference = now if now is not None else datetime.now(UTC)
    if not isinstance(reference, datetime) or reference.tzinfo is None:
        raise ValueError('Invalid reference time')
    prepared = []
    unresolved = []
    for raw in payload:
        if not isinstance(raw, dict):
            continue
        raw_type, raw_status = raw.get('type'), raw.get('status')
        if (not isinstance(raw_type, str) or raw_type.strip().casefold() != 'game'
                or not isinstance(raw_status, str) or raw_status.strip().casefold() != 'active'
                or _gamerpower_is_non_claimable(raw)):
            continue
        raw_id = raw.get('id')
        identity = str(raw_id) if type(raw_id) is int else raw_id
        source_url = content_validation.gamerpower_source_url(raw.get('gamerpower_url'))
        title = raw.get('title')
        if not isinstance(identity, str) or not source_url or not isinstance(title, str):
            continue
        # Validate every non-URL field before performing any bounded resolver I/O.
        record = {'source': 'gamerpower', 'external_id': identity, 'title': title,
                  'kind': 'game_giveaway', 'status': 'active', 'ends_at': raw.get('end_date'),
                  'source_url': source_url, 'store_url': 'https://store.steampowered.com/app/1/'}
        record = content_validation.validate_offer(record, now=reference)
        if record is None:
            continue
        # The validator returns only publishable fields; retain the already-checked
        # classification while an indirect store URL is resolved and revalidated.
        record['kind'] = 'game_giveaway'
        record['status'] = 'active'
        record['store_url'] = None
        direct = content_validation.storefront_url(raw.get('store_url'))
        if direct is None:
            for key in ('direct_url', 'game_url', 'url', 'open_giveaway_url', 'open_giveaway'):
                direct = content_validation.storefront_url(raw.get(key))
                if direct is not None:
                    break
        if direct is not None:
            record['store_url'] = direct
            prepared.append(record)
            continue
        open_url = raw.get('open_giveaway_url') or raw.get('open_giveaway')
        if _gamerpower_url(open_url):
            unresolved.append((raw, record, open_url))

    unresolved.sort(key=lambda item: _gamerpower_published_at(item[0]), reverse=True)
    unresolved = unresolved[:_MAX_GAMERPOWER_RESOLVES]
    if unresolved:
        resolver = PublicAddressResolver(host=_HOST)
        connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False, limit=5)
        timeout = aiohttp.ClientTimeout(total=12, connect=5, sock_read=8)
        try:
            async with aiohttp.ClientSession(
                connector=connector, timeout=timeout, trust_env=False, auto_decompress=False,
                headers={'Accept': 'text/html,application/xhtml+xml', 'Accept-Encoding': 'identity'},
            ) as session:
                semaphore = asyncio.Semaphore(5)

                async def enrich(raw, record, open_url):
                    try:
                        async with semaphore:
                            store = await _resolve_gamerpower_store_url(session, open_url)
                    except (aiohttp.ClientError, TimeoutError, OSError, SourceFetchError, ValueError):
                        return None
                    if store is None:
                        return None
                    record['store_url'] = store
                    return record if content_validation.validate_offer(record, now=reference) is not None else None

                results = await asyncio.gather(*(enrich(*row) for row in unresolved))
                prepared.extend(record for record in results if record is not None)
        finally:
            await resolver.close()
    seen = set()
    result = []
    for record in prepared:
        if record['external_id'] in seen:
            continue
        seen.add(record['external_id'])
        result.append(record)
    return result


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
