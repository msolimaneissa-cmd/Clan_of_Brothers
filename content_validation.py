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
    source_url = _https_url(record.get('source_url'), _SOURCE_HOSTS[source])
    store_url = _https_url(record.get('store_url'), _STORE_HOSTS)
    if source_url is None or store_url is None:
        return None
    return {'source': source, 'external_id': identity, 'title': title,
            'kind': 'game_giveaway', 'ends_at': end.isoformat(),
            'source_url': source_url, 'store_url': store_url}
