"""Cached, on-demand client for MetaForge's documented ROB RUN JSON endpoints.

The public API page documents routes and usage limits but not payload schemas.
This module therefore validates transport boundaries and exposes JSON as-is,
without assuming fields, image keys, or a particular response envelope.
"""
import asyncio
import email.utils
import ipaddress
import json
import math
import re
import socket
import time
import unicodedata
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import UTC

import aiohttp

import config as C


API_BASE_URL = "https://metaforge.app/api/rob-run"
API_DOCS_URL = "https://metaforge.app/api-access"
ATTRIBUTION_URL = "https://metaforge.app/rob-run"
USER_AGENT = "Clan of Brothers Discord Bot"
MAX_REQUESTS_PER_MINUTE = 15  # Below MetaForge Free's documented limit of 20/minute.
RATE_WINDOW_SECONDS = 60
MAX_CACHE_ENTRIES = 16
MAX_RESPONSE_BYTES = C.ROB_RUN_MAX_RESPONSE_BYTES
MAX_RENDER_CHARS = 3_200


@dataclass(frozen=True, slots=True)
class EndpointSpec:
    label: str
    path: str
    cache_seconds: int
    max_stale_seconds: int


_ENDPOINTS = {
    "players": EndpointSpec("Player count", "players", 300, 1_800),
    "servers": EndpointSpec("Server status", "servers", 300, 1_800),
    "items": EndpointSpec("Items", "items", 43_200, 172_800),
    "weapons": EndpointSpec("Weapons", "weapons", 43_200, 172_800),
    "heists": EndpointSpec("Heists", "heists", 43_200, 172_800),
    "shipments": EndpointSpec("Shipments", "shipments", 43_200, 172_800),
    "realm": EndpointSpec("Realm and State rules", "realm", 43_200, 172_800),
}
_HISTORY_SPEC = EndpointSpec("Server population history", "", 900, 1_800)
_REGION_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}\Z")
_SERVER_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_BIDI_UNSAFE = {"RLE", "LRE", "RLO", "LRO", "PDF", "RLI", "LRI", "FSI", "PDI"}


class RobRunApiError(RuntimeError):
    """Bounded error code safe to show without exposing URLs or response bodies."""

    def __init__(self, code):
        if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", code):
            code = "api_request_failed"
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class ApiResult:
    payload: object
    fetched_at: float
    stale: bool
    age_seconds: int
    cache_hit: bool


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    payload: object
    fetched_at: float
    stored_monotonic: float
    cache_seconds: int
    max_stale_seconds: int


class _MetaForgeResolver(aiohttp.abc.AbstractResolver):
    """Resolve only MetaForge's documented host and reject non-public addresses."""

    def __init__(self):
        self._inner = aiohttp.resolver.DefaultResolver()

    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        if host != "metaforge.app" or port != 443:
            raise RobRunApiError("unexpected_api_destination")
        records = await self._inner.resolve(host, port, family)
        if not records or len(records) > 16 or any(
            not _is_public_address(record.get("host", "")) for record in records
        ):
            raise RobRunApiError("unsafe_api_dns")
        return records

    async def close(self):
        await self._inner.close()


def _is_public_address(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return (address.is_global and not address.is_multicast and not address.is_reserved
            and not address.is_loopback and not address.is_link_local
            and not getattr(address, "ipv4_mapped", None))


def endpoint_path(endpoint: str, *, region: str | None = None, server_id: str | None = None):
    """Map a UI choice to a fixed documented route; never accept arbitrary paths."""
    if not isinstance(endpoint, str):
        raise RobRunApiError("unsupported_api_endpoint")
    if endpoint == "server-history":
        if not isinstance(region, str) or not isinstance(server_id, str):
            raise RobRunApiError("server_history_requires_region_and_id")
        normalized_region = region.strip().casefold()
        normalized_id = server_id.strip()
        if (not _REGION_RE.fullmatch(normalized_region)
                or not _SERVER_ID_RE.fullmatch(normalized_id)):
            raise RobRunApiError("invalid_server_history_identifier")
        return f"servers/{normalized_region}/{normalized_id}/history", _HISTORY_SPEC
    if endpoint not in _ENDPOINTS:
        raise RobRunApiError("unsupported_api_endpoint")
    if region is not None or server_id is not None:
        raise RobRunApiError("server_history_identifiers_not_applicable")
    spec = _ENDPOINTS[endpoint]
    return spec.path, spec


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise ValueError(f"non-standard JSON constant: {value}")


def _finite_json_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite JSON number")
    return number


def _retry_after_seconds(value, *, now=None):
    now = time.time() if now is None else now
    seconds = None
    if isinstance(value, str) and len(value) <= 128:
        try:
            seconds = float(value.strip())
        except ValueError:
            try:
                parsed = email.utils.parsedate_to_datetime(value)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                seconds = parsed.timestamp() - now
            except (TypeError, ValueError, OverflowError):
                seconds = None
    if seconds is None or not math.isfinite(seconds):
        return 60.0
    return min(3_600.0, max(1.0, seconds))


class _RequestBudget:
    """Process-local sliding window and server-directed Retry-After backoff."""

    def __init__(self, *, limit=MAX_REQUESTS_PER_MINUTE, window=RATE_WINDOW_SECONDS):
        self.limit = limit
        self.window = window
        self._timestamps = deque()
        self._blocked_until = 0.0
        self._lock = asyncio.Lock()

    async def reserve(self):
        async with self._lock:
            now = time.monotonic()
            if now < self._blocked_until:
                raise RobRunApiError("api_retry_after_active")
            while self._timestamps and now - self._timestamps[0] >= self.window:
                self._timestamps.popleft()
            if len(self._timestamps) >= self.limit:
                raise RobRunApiError("local_api_rate_limit")
            self._timestamps.append(now)

    async def block_for(self, seconds):
        async with self._lock:
            self._blocked_until = max(self._blocked_until, time.monotonic() + seconds)


class MetaForgeRobRunApi:
    """Fetch only documented endpoints; cache successful payloads in process memory."""

    def __init__(self, *, request_budget=None):
        self._cache = OrderedDict()
        # Serialize uncached requests across the one documented host. This also
        # coalesces same-key callers and avoids unbounded per-server lock state.
        self._request_lock = asyncio.Lock()
        self._request_budget = request_budget or _RequestBudget()

    def _result_from_cache(self, entry, *, stale):
        age = max(0, int(time.monotonic() - entry.stored_monotonic))
        return ApiResult(
            payload=entry.payload, fetched_at=entry.fetched_at, stale=stale,
            age_seconds=age, cache_hit=True,
        )

    def _stale_fallback(self, entry, error):
        if entry is not None:
            age = max(0, time.monotonic() - entry.stored_monotonic)
            if age <= entry.max_stale_seconds:
                return self._result_from_cache(entry, stale=True)
        raise error

    async def fetch(self, endpoint: str, *, region: str | None = None,
                    server_id: str | None = None) -> ApiResult:
        path, spec = endpoint_path(endpoint, region=region, server_id=server_id)
        key = path
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached is not None and now - cached.stored_monotonic < cached.cache_seconds:
            self._cache.move_to_end(key)
            return self._result_from_cache(cached, stale=False)

        async with self._request_lock:
            now = time.monotonic()
            cached = self._cache.get(key)
            if cached is not None and now - cached.stored_monotonic < cached.cache_seconds:
                self._cache.move_to_end(key)
                return self._result_from_cache(cached, stale=False)
            try:
                await self._request_budget.reserve()
                payload = await self._fetch_json(path)
            except RobRunApiError as exc:
                return self._stale_fallback(cached, exc)
            entry = _CacheEntry(
                payload=payload, fetched_at=time.time(), stored_monotonic=time.monotonic(),
                cache_seconds=spec.cache_seconds, max_stale_seconds=spec.max_stale_seconds,
            )
            self._cache[key] = entry
            self._cache.move_to_end(key)
            while len(self._cache) > MAX_CACHE_ENTRIES:
                self._cache.popitem(last=False)
            return ApiResult(
                payload=payload, fetched_at=entry.fetched_at, stale=False,
                age_seconds=0, cache_hit=False,
            )

    async def _fetch_json(self, path):
        # `path` is constructed only from the documented endpoint map and validated IDs.
        url = f"{API_BASE_URL}/{path}"
        resolver = _MetaForgeResolver()
        connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False, limit=1)
        timeout = aiohttp.ClientTimeout(total=20, connect=5, sock_read=12)
        try:
            async with aiohttp.ClientSession(
                connector=connector, timeout=timeout, trust_env=False, auto_decompress=False,
                headers={
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                    "User-Agent": USER_AGENT,
                },
            ) as session:
                async with session.get(url, allow_redirects=False, ssl=True) as response:
                    if response.status == 429:
                        retry_after = _retry_after_seconds(response.headers.get("Retry-After"))
                        await self._request_budget.block_for(retry_after)
                        raise RobRunApiError("api_rate_limited")
                    if response.status != 200:
                        raise RobRunApiError("api_http_error")
                    if (response.content_type != "application/json"
                            or response.headers.get("Content-Encoding", "identity").casefold() != "identity"):
                        raise RobRunApiError("api_unexpected_response_type")
                    if response.content_length is not None and response.content_length > MAX_RESPONSE_BYTES:
                        raise RobRunApiError("api_response_too_large")
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(16_384):
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE_BYTES:
                            raise RobRunApiError("api_response_too_large")
            try:
                return await asyncio.to_thread(
                    json.loads, body, object_pairs_hook=_unique_json_object,
                    parse_constant=_reject_json_constant, parse_float=_finite_json_float,
                )
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                raise RobRunApiError("api_invalid_json") from exc
        except RobRunApiError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
            raise RobRunApiError("api_request_failed") from exc
        finally:
            await resolver.close()


def _safe_json_for_display(value):
    result = []
    for char in value:
        if char == "`":
            result.append(r"\u0060")
        elif (unicodedata.bidirectional(char) in _BIDI_UNSAFE
              or char in "\u061c\u200e\u200f"):
            result.append(f"\\u{ord(char):04x}")
        else:
            result.append(char)
    return "".join(result)


def _split_text(value, *, max_chars=MAX_RENDER_CHARS):
    pages = []
    current = []
    current_len = 0
    for line in value.splitlines(keepends=True) or [value]:
        remaining = line
        while remaining:
            available = max_chars - current_len
            if available <= 0:
                pages.append("".join(current))
                current, current_len = [], 0
                available = max_chars
            piece, remaining = remaining[:available], remaining[available:]
            current.append(piece)
            current_len += len(piece)
            if current_len >= max_chars:
                pages.append("".join(current))
                current, current_len = [], 0
    if current or not pages:
        pages.append("".join(current))
    return tuple(pages)


def json_pages(payload, *, query=None, max_chars=MAX_RENDER_CHARS):
    """Format arbitrary JSON for bounded Discord pages without assuming its schema."""
    if query is not None and not isinstance(query, str):
        raise RobRunApiError("api_invalid_search")
    if type(max_chars) is not int or not 256 <= max_chars <= 3_500:
        raise ValueError("JSON page size must remain within Discord's safe embed budget")
    try:
        text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise RobRunApiError("api_payload_not_renderable") from exc
    if not isinstance(text, str) or not text:
        text = "null"
    if query is not None and query.strip():
        needle = query.casefold().strip()
        lines = text.splitlines()
        hits = [index for index, line in enumerate(lines) if needle in line.casefold()]
        if not hits:
            return ()
        ranges = []
        for index in hits[:40]:
            start, end = max(0, index - 2), min(len(lines), index + 3)
            if ranges and start <= ranges[-1][1]:
                ranges[-1] = (ranges[-1][0], max(ranges[-1][1], end))
            else:
                ranges.append((start, end))
        excerpt = []
        previous_end = 0
        for start, end in ranges:
            if excerpt and start > previous_end:
                excerpt.append("… matching excerpt …\n")
            excerpt.extend(lines[start:end])
            previous_end = end
        text = "\n".join(excerpt)
    return _split_text(_safe_json_for_display(text), max_chars=max_chars)


def endpoint_label(endpoint):
    if endpoint == "server-history":
        return _HISTORY_SPEC.label
    spec = _ENDPOINTS.get(endpoint)
    if spec is None:
        raise RobRunApiError("unsupported_api_endpoint")
    return spec.label


__all__ = [
    "API_BASE_URL", "API_DOCS_URL", "ATTRIBUTION_URL", "USER_AGENT",
    "MAX_REQUESTS_PER_MINUTE", "MAX_RESPONSE_BYTES", "EndpointSpec", "ApiResult",
    "RobRunApiError", "MetaForgeRobRunApi", "endpoint_path", "endpoint_label", "json_pages",
]
