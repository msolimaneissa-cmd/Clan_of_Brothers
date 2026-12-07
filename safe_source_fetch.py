"""Bounded, opt-in read-only fetches from two fixed content endpoints.

No bot task calls this module yet. It does not validate store price or publish;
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
# Public Steam endpoint, fixed to CS2. The API aggregates news; it does not
# guarantee all articles originate from the game's publisher.
_NEWS_ENDPOINT = 'https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?appid=730&count=20&maxlength=1'
_NEWS_APP_ID = 730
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
        if host not in (_HOST, _NEWS_HOST):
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


async def fetch_steam_news():
    """Fetch one fixed public game feed; never accept arbitrary hosts or game IDs."""
    resolver = PublicAddressResolver(host=_NEWS_HOST)
    connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False, limit=2)
    timeout = aiohttp.ClientTimeout(total=15, connect=5, sock_read=8)
    try:
        async with (aiohttp.ClientSession(
            connector=connector, timeout=timeout, trust_env=False, auto_decompress=False,
            headers={'Accept': 'application/json', 'Accept-Encoding': 'identity'},
        ) as session, session.get(_NEWS_ENDPOINT, allow_redirects=False) as response):
            return await _read_response(response, news=True)
    finally:
        await resolver.close()


def summarize_steam_news(payload, *, now=None):
    """Count conservative recent news candidates; never return article text/links.

    Steam aggregates sources; a syntactically valid item does not prove the
    publisher, content, final browser destination or accuracy. No publication.
    """
    import re
    import time
    import unicodedata

    import content_validation

    if not isinstance(payload, dict) or not isinstance(payload.get('appnews'), dict):
        raise SourceFetchError('Invalid news response')
    data = payload['appnews']
    items = data.get('newsitems')
    if (not isinstance(data.get('appid'), int) or isinstance(data.get('appid'), bool)
            or data.get('appid') != _NEWS_APP_ID
            or not isinstance(items, list) or len(items) > _NEWS_MAX_ITEMS):
        raise SourceFetchError('Unexpected game or news item count')
    reference = time.time() if now is None else now
    if (not isinstance(reference, (int, float)) or isinstance(reference, bool)
            or not 0 < reference < 2**40):
        raise ValueError('Invalid reference time')
    candidates = skipped = 0
    seen = set()
    for row in items:
        if not isinstance(row, dict):
            skipped += 1
            continue
        identity, title, date = row.get('gid'), row.get('title'), row.get('date')
        url = content_validation.steam_news_url(row.get('url'))
        valid = (isinstance(identity, str) and re.fullmatch(r'[0-9]{1,30}', identity)
                 and isinstance(title, str) and 0 < len(title.strip()) <= 200
                 and not any(unicodedata.category(ch) in ('Cc', 'Cf') for ch in title)
                 and isinstance(date, int) and not isinstance(date, bool)
                 and reference - 30 * 86400 <= date <= reference
                 and isinstance(row.get('appid'), int) and not isinstance(row.get('appid'), bool)
                 and row.get('appid') == _NEWS_APP_ID
                 and row.get('is_external_url') is False and url is not None
                 and identity not in seen)
        if not valid:
            skipped += 1
            continue
        seen.add(identity)
        candidates += 1
    return candidates, skipped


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
