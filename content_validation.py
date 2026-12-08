"""Conservative offline validation for draft news and game-offer records.

URL syntax and a hostname allowlist are necessary but not sufficient to fetch a
URL safely. This module never resolves DNS or makes requests. Any future fetcher
must independently defend against SSRF, redirects, large bodies and timeouts.
"""
import re
import unicodedata
from datetime import UTC, datetime
from urllib.parse import urlsplit

_SOURCE_HOSTS = {'gamerpower': {'www.gamerpower.com', 'gamerpower.com'}}
_STORE_HOSTS = {
    'store.steampowered.com', 'store.epicgames.com', 'www.gog.com',
}


def _https_url(value, hosts):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    if value != value.strip() or any(ord(c) < 33 or ord(c) == 127 for c in value):
        return None
    try:
        parts = urlsplit(value)
        if (parts.scheme.lower() != 'https' or parts.hostname not in hosts
                or parts.username is not None or parts.password is not None
                or parts.port not in (None, 443) or not parts.path.startswith('/')
                or parts.fragment or '\\' in value):
            return None
    except ValueError:
        return None
    return value


def steam_news_url(value):
    """Syntactic allowlist only; does not verify redirects or publisher identity."""
    return _https_url(value, {'store.steampowered.com', 'steamcommunity.com'})


def gamerpower_source_url(value):
    """Accept only a canonical GamerPower giveaway page, not an arbitrary endpoint."""
    url = _https_url(value, _SOURCE_HOSTS['gamerpower'])
    if url is None:
        return None
    try:
        path = urlsplit(url).path
    except ValueError:
        return None
    canonical = (re.fullmatch(r'/giveaway/[A-Za-z0-9_-]{1,100}/?', path, flags=re.IGNORECASE)
                 or re.fullmatch(r'/free-game-[A-Za-z0-9_-]{1,100}/?', path, flags=re.IGNORECASE))
    return url if canonical else None


def storefront_url(value):
    """Accept only a known store's canonical game/product path, not its homepage."""
    url = _https_url(value, _STORE_HOSTS)
    if url is None:
        return None
    try:
        parts = urlsplit(url)
        host, path = parts.hostname, parts.path
    except ValueError:
        return None
    patterns = {
        'store.steampowered.com': r'^/(?:agecheck/)?(?:app|sub|bundle)/[0-9]+(?:/|$)',
        'store.epicgames.com': r'^/(?:store/)?(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:p|b)/[^/?#]+(?:/|$)',
        'www.gog.com': r'^/(?:[a-z]{2}/)?game/[^/?#]+(?:/|$)',
    }
    pattern = patterns.get(host)
    return url if pattern is not None and re.match(pattern, path, flags=re.IGNORECASE) else None


def _utc_datetime(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
        return parsed.astimezone(UTC) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def validate_offer(record, *, now=None):
    """Return a minimal record or None; unknown expiry/type is not publishable.

    This is a preliminary policy, not proof that an offer is valid or free on
    the store. Publication remains disabled pending upstream verification.
    """
    if not isinstance(record, dict):
        return None
    source = record.get('source')
    if not isinstance(source, str) or source not in _SOURCE_HOSTS:
        return None
    identity = record.get('external_id')
    title = record.get('title')
    if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', identity):
        return None
    if not isinstance(title, str):
        return None
    # Strip directional marks emitted by bidi_fix; reject overrides, embeddings,
    # zero-width characters and other controls rather than silently trusting them.
    title = title.translate(str.maketrans('', '', '\u200e\u200f\u2066\u2067\u2069'))
    if any(unicodedata.category(c) in ('Cc', 'Cf') for c in title):
        return None
    title = ' '.join(unicodedata.normalize('NFKC', title).split())
    if not title or len(title) > 200 or any(unicodedata.category(c) in ('Cc', 'Cf') for c in title):
        return None
    # Explicit upstream classification is mandatory; never infer a free game
    # merely from a title or an unverified URL.
    if record.get('kind') != 'game_giveaway' or record.get('status') != 'active':
        return None
    end = _utc_datetime(record.get('ends_at'))
    reference = now if now is not None else datetime.now(UTC)
    if not isinstance(reference, datetime) or reference.tzinfo is None or end is None:
        return None
    if end <= reference.astimezone(UTC):
        return None
    source_url = gamerpower_source_url(record.get('source_url'))
    store_url = storefront_url(record.get('store_url'))
    if source_url is None or store_url is None:
        return None
    return {'source': source, 'external_id': identity, 'title': title,
            'kind': 'game_giveaway', 'ends_at': end.isoformat(),
            'source_url': source_url, 'store_url': store_url}


def validate_news(record, *, now=None):
    """Validate a bounded Steam news item; syntax is not publisher verification."""
    import safe_source_fetch

    if not isinstance(record, dict):
        return None
    game = record.get('game_id')
    try:
        app_id = safe_source_fetch._news_app(game)
    except ValueError:
        return None
    return _validate_news_fields(record, app_id, f'steamnews-{game}', game, now=now)


def validate_dynamic_news(record, *, now=None):
    """Validate a response whose app ID and label were supplied by guild settings."""
    import dynamic_news_games

    if not isinstance(record, dict):
        return None
    app_id, name = record.get('dynamic_app_id'), record.get('dynamic_game_name')
    try:
        dynamic_news_games._key(1, app_id)
        if dynamic_news_games._name(name) != name:
            return None
    except (ValueError, TypeError):
        return None
    return _validate_news_fields(record, app_id, f'steamapp-{app_id}', name, now=now)


def _validate_news_fields(record, app_id, source, game, *, now=None):
    import time

    identity, title, date = record.get('gid'), record.get('title'), record.get('date')
    url = steam_news_url(record.get('url'))
    reference = time.time() if now is None else now
    if (not isinstance(reference, (int, float)) or isinstance(reference, bool) or not 0 < reference < 2**40
            or not isinstance(identity, str) or not re.fullmatch(r'[0-9]{1,30}', identity)
            or not isinstance(title, str) or not 0 < len(title.strip()) <= 200
            or any(unicodedata.category(ch) in ('Cc', 'Cf') for ch in title)
            or not isinstance(date, int) or isinstance(date, bool) or not reference - 30 * 86400 <= date <= reference
            or type(record.get('appid')) is not int or record['appid'] != app_id
            or record.get('is_external_url') is not False or url is None):
        return None
    return {'source': source, 'external_id': identity,
            'title': ' '.join(title.split()), 'url': url, 'date': date, 'game_id': game}
