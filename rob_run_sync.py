"""Opt-in ROB RUN JSON feed fetcher with strict host, time, and size bounds.

The JSON shape is a deliberately small adapter contract, not a guessed MetaForge
endpoint. No request is possible until an operator supplies an exact authorized
HTTPS endpoint and host allowlist and explicitly enables both feature gates.
"""
import asyncio
import hashlib
import ipaddress
import json
import re
import socket
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import unquote, urlsplit

import aiohttp

import config as C
import rob_run_state


class RobRunSourceError(RuntimeError):
    """The endpoint or payload did not meet the approved-source contract."""

    def __init__(self, code):
        if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", code):
            code = "source_failed"
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class SourceConfig:
    endpoint: str
    host: str
    link_host: str
    fingerprint: str


def _valid_hostname(host):
    if (not isinstance(host, str) or not 1 <= len(host) <= 253 or host != host.lower()
            or host.endswith(".") or not host.isascii()):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return False
    labels = host.split(".")
    return (len(labels) >= 2 and all(
        1 <= len(label) <= 63 and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
        for label in labels
    ))


def _validated_endpoint(value, allowed_host):
    if (not isinstance(value, str) or not value or value != value.strip() or len(value) > 2048
            or any(ord(char) < 33 or ord(char) == 127 for char in value) or "\\" in value):
        raise RobRunSourceError("invalid_source_endpoint")
    if not _valid_hostname(allowed_host):
        raise RobRunSourceError("invalid_source_host_allowlist")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise RobRunSourceError("invalid_source_endpoint") from exc
    if (parts.scheme != "https" or host != allowed_host or parts.username is not None
            or parts.password is not None or port not in (None, 443)
            or not parts.path.startswith("/") or parts.query or parts.fragment):
        raise RobRunSourceError("source_endpoint_outside_allowlist")
    path = unquote(parts.path)
    if (len(path) > 1024 or any(segment in (".", "..") for segment in path.split("/"))
            or any(ord(char) < 32 or ord(char) == 127 for char in path)):
        raise RobRunSourceError("invalid_source_endpoint")
    return parts.geturl(), host


def load_source_config(*, enabled=None, authorized=None, endpoint=None, host=None, link_host=None):
    """Validate an explicitly configured source; defaults read only static env values."""
    enabled = C.ROB_RUN_SYNC_ENABLED if enabled is None else enabled
    authorized = C.ROB_RUN_SOURCE_AUTHORIZED if authorized is None else authorized
    endpoint = C.ROB_RUN_SOURCE_URL if endpoint is None else endpoint
    host = C.ROB_RUN_SOURCE_HOST if host is None else host
    link_host = C.ROB_RUN_SOURCE_LINK_HOST if link_host is None else link_host
    if enabled is not True:
        raise RobRunSourceError("sync_disabled")
    if authorized is not True:
        raise RobRunSourceError("source_permission_not_confirmed")
    endpoint, parsed_host = _validated_endpoint(endpoint, host)
    link_host = link_host or parsed_host
    if not _valid_hostname(link_host):
        raise RobRunSourceError("invalid_source_link_host")
    identity = (endpoint + "\n" + parsed_host + "\n" + link_host).encode("utf-8")
    return SourceConfig(endpoint, parsed_host, link_host, hashlib.sha256(identity).hexdigest())


def source_configuration_status():
    """Return a non-sensitive operator-facing reason without echoing URLs or hostnames."""
    try:
        source = load_source_config()
    except RobRunSourceError as exc:
        labels = {
            "sync_disabled": "paused_disabled",
            "source_permission_not_confirmed": "paused_permission_gate",
            "invalid_source_endpoint": "source_config_invalid",
            "source_endpoint_outside_allowlist": "source_endpoint_not_allowlisted",
            "invalid_source_host_allowlist": "source_host_allowlist_invalid",
            "invalid_source_link_host": "source_link_host_invalid",
        }
        return None, labels.get(exc.code, "source_config_invalid")
    return source, "ready"


def _public_address(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return (address.is_global and not address.is_multicast and not address.is_reserved
            and not address.is_loopback and not address.is_link_local
            and not getattr(address, "ipv4_mapped", None))


class _ApprovedHostResolver(aiohttp.abc.AbstractResolver):
    """Resolve only the configured FQDN and reject every non-public DNS result."""

    def __init__(self, host):
        self._host = host
        self._inner = aiohttp.resolver.DefaultResolver()

    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        if host != self._host or port != 443:
            raise RobRunSourceError("unexpected_source_destination")
        records = await self._inner.resolve(host, port, family)
        if (not records or len(records) > 16
                or any(not _public_address(row.get("host", "")) for row in records)):
            raise RobRunSourceError("unsafe_source_dns")
        return records

    async def close(self):
        await self._inner.close()


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _parse_generated_at(value, *, now, max_age):
    if not isinstance(value, str) or len(value) > 64:
        raise RobRunSourceError("invalid_feed_timestamp")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise RobRunSourceError("invalid_feed_timestamp") from exc
    if parsed.tzinfo is None:
        raise RobRunSourceError("timezone_missing_from_feed_timestamp")
    stamp = parsed.timestamp()
    if not 0 < stamp < 2**40 or stamp > now + 300:
        raise RobRunSourceError("feed_timestamp_out_of_range")
    if now - stamp > max_age:
        raise RobRunSourceError("feed_too_old")
    return stamp


_BIDI_OVERRIDE_CLASSES = {"RLE", "LRE", "RLO", "LRO", "PDF", "RLI", "LRI", "FSI", "PDI"}


def _invalid_text_character(char, *, allow_layout=False):
    category = unicodedata.category(char)
    if category in ("Cs", "Cc"):
        return not (allow_layout and char in "\n\t")
    return unicodedata.bidirectional(char) in _BIDI_OVERRIDE_CLASSES or char in "\u061c\u200e\u200f"


def _validate_source_url(value, allowed_host):
    if (not isinstance(value, str) or not value or value != value.strip() or len(value) > 512
            or any(ord(char) < 33 or ord(char) == 127 for char in value) or "\\" in value):
        raise RobRunSourceError("invalid_source_link")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise RobRunSourceError("invalid_source_link") from exc
    if (parts.scheme != "https" or parts.hostname != allowed_host or parts.username is not None
            or parts.password is not None or port not in (None, 443) or not parts.path.startswith("/")
            or parts.query or parts.fragment):
        raise RobRunSourceError("source_link_outside_allowlist")
    path = unquote(parts.path)
    if (any(segment in (".", "..") for segment in path.split("/"))
            or any(ord(char) < 32 or ord(char) == 127 for char in path)):
        raise RobRunSourceError("invalid_source_link")
    return parts.geturl()


def validate_source_url(value, allowed_host):
    """Validate a canonical source link for display without fetching it."""
    if not _valid_hostname(allowed_host):
        raise RobRunSourceError("invalid_source_link_host")
    return _validate_source_url(value, allowed_host)


def _normalize_feed(payload, config, *, now=None, max_age=None):
    now = datetime.now(UTC).timestamp() if now is None else now
    max_age = C.ROB_RUN_MAX_STALE_SECONDS if max_age is None else max_age
    if not isinstance(payload, dict) or set(payload) != {"schema_version", "generated_at", "sections"}:
        raise RobRunSourceError("invalid_feed_shape")
    if type(payload["schema_version"]) is not int or payload["schema_version"] != 1:
        raise RobRunSourceError("unsupported_feed_schema")
    generated_at = _parse_generated_at(payload["generated_at"], now=now, max_age=max_age)
    raw_sections = payload["sections"]
    if not isinstance(raw_sections, list) or len(raw_sections) != len(rob_run_state.SECTIONS):
        raise RobRunSourceError("incomplete_section_inventory")
    sections = []
    seen = set()
    for row in raw_sections:
        if not isinstance(row, dict) or set(row) != {"id", "title", "content", "source_url"}:
            raise RobRunSourceError("invalid_section_shape")
        section = row["id"]
        if not isinstance(section, str) or section not in rob_run_state.SECTIONS or section in seen:
            raise RobRunSourceError("invalid_or_duplicate_section")
        title = row["title"]
        content = row["content"]
        if (not isinstance(title, str) or not title.strip() or len(title.strip()) > 256
                or any(_invalid_text_character(char) for char in title)):
            raise RobRunSourceError("invalid_section_title")
        if (not isinstance(content, str) or not content.strip()
                or len(content) > 30_000):
            raise RobRunSourceError("invalid_or_oversized_section_content")
        content = content.replace("\r\n", "\n").replace("\r", "\n").strip()
        if (not content or len(content) > 30_000
                or any(_invalid_text_character(char, allow_layout=True) for char in content)):
            raise RobRunSourceError("invalid_or_oversized_section_content")
        source_url = _validate_source_url(row["source_url"], config.link_host)
        canonical = json.dumps(
            {"id": section, "title": title.strip(), "content": content, "source_url": source_url},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        sections.append({
            "section": section,
            "content_hash": hashlib.sha256(canonical).hexdigest(),
            "title": title.strip(),
            "content_text": content,
            "source_url": source_url,
        })
        seen.add(section)
    if seen != set(rob_run_state.SECTIONS):
        raise RobRunSourceError("incomplete_section_inventory")
    sections.sort(key=lambda item: item["section"])
    feed_canonical = json.dumps(
        [{"section": item["section"], "content_hash": item["content_hash"]} for item in sections],
        ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("ascii")
    return sections, generated_at, hashlib.sha256(feed_canonical).hexdigest()


async def _read_bounded_json(response, *, max_bytes):
    if response.status != 200:
        raise RobRunSourceError("unexpected_http_status")
    if (response.content_type != "application/json"
            or response.headers.get("Content-Encoding", "identity").casefold() != "identity"):
        raise RobRunSourceError("unexpected_response_type_or_encoding")
    if response.content_length is not None and response.content_length > max_bytes:
        raise RobRunSourceError("response_too_large")
    body = bytearray()
    async for chunk in response.content.iter_chunked(16_384):
        body.extend(chunk)
        if len(body) > max_bytes:
            raise RobRunSourceError("response_too_large")
    try:
        return await asyncio.to_thread(json.loads, body, object_pairs_hook=_unique_json_object)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise RobRunSourceError("invalid_json") from exc


async def fetch_feed(config, *, now=None):
    """Fetch exactly one configured JSON endpoint; no redirect, cookie, proxy or compression."""
    if not isinstance(config, SourceConfig):
        raise TypeError("A validated ROB RUN SourceConfig is required")
    resolver = _ApprovedHostResolver(config.host)
    connector = aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False, limit=1)
    timeout = aiohttp.ClientTimeout(
        total=C.ROB_RUN_REQUEST_TIMEOUT_SECONDS,
        connect=C.ROB_RUN_CONNECT_TIMEOUT_SECONDS,
        sock_read=C.ROB_RUN_REQUEST_TIMEOUT_SECONDS,
    )
    try:
        async with aiohttp.ClientSession(
            connector=connector, timeout=timeout, trust_env=False, auto_decompress=False,
            headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        ) as session:
            async with session.get(config.endpoint, allow_redirects=False, ssl=True) as response:
                payload = await _read_bounded_json(response, max_bytes=C.ROB_RUN_MAX_RESPONSE_BYTES)
                etag = response.headers.get("ETag")
                last_modified = response.headers.get("Last-Modified")
                if etag is not None and (len(etag) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in etag)):
                    raise RobRunSourceError("invalid_response_validator")
                if (last_modified is not None
                        and (len(last_modified) > 128 or any(ord(char) < 32 or ord(char) == 127 for char in last_modified))):
                    raise RobRunSourceError("invalid_response_validator")
    except RobRunSourceError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
        raise RobRunSourceError("source_request_failed") from exc
    finally:
        await resolver.close()
    sections, generated_at, feed_hash = _normalize_feed(payload, config, now=now)
    return {
        "sections": sections,
        "generated_at": generated_at,
        "feed_hash": feed_hash,
        "etag": etag,
        "last_modified": last_modified,
    }


__all__ = [
    "RobRunSourceError", "SourceConfig", "load_source_config", "source_configuration_status",
    "fetch_feed", "validate_source_url", "_normalize_feed", "_validated_endpoint", "_validate_source_url",
]
