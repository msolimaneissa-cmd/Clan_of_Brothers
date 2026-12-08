"""Deterministic ROB RUN feed/parser security tests; network is always mocked or absent."""
import json
from datetime import UTC, datetime

import pytest

import rob_run_sync as sync


_NOW = 1_800_000_000


def _config(**kwargs):
    options = {
        "enabled": True,
        "authorized": True,
        "endpoint": "https://api.example.org/v1/rob-run/snapshot",
        "host": "api.example.org",
        "link_host": "docs.example.org",
    }
    options.update(kwargs)
    return sync.load_source_config(**options)


def _payload(*, generated_at=None, content_version=1):
    stamp = datetime.fromtimestamp(_NOW if generated_at is None else generated_at, UTC).isoformat()
    return {
        "schema_version": 1,
        "generated_at": stamp,
        "sections": [
            {
                "id": section,
                "title": f"{section.title()} data",
                "content": f"Item count: {content_version}\nLocation: zone {content_version}",
                "source_url": f"https://docs.example.org/rob-run/{section}",
            }
            for section in ("collections", "database", "maps")
        ],
    }


def test_source_configuration_requires_two_opt_in_gates_and_exact_https_host():
    with pytest.raises(sync.RobRunSourceError, match="sync_disabled"):
        sync.load_source_config(enabled=False, authorized=True, endpoint="https://api.example.org/feed",
                                host="api.example.org")
    with pytest.raises(sync.RobRunSourceError, match="source_permission_not_confirmed"):
        sync.load_source_config(enabled=True, authorized=False, endpoint="https://api.example.org/feed",
                                host="api.example.org")
    source = _config()
    assert source.host == "api.example.org"
    assert source.link_host == "docs.example.org"
    assert len(source.fingerprint) == 64
    assert source.fingerprint != _config(endpoint="https://api.example.org/v1/rob-run/other").fingerprint


@pytest.mark.parametrize("endpoint,host", [
    ("http://api.example.org/feed", "api.example.org"),
    ("https://other.example.org/feed", "api.example.org"),
    ("https://user:pass@api.example.org/feed", "api.example.org"),
    ("https://api.example.org:444/feed", "api.example.org"),
    ("https://api.example.org/feed?token=secret", "api.example.org"),
    ("https://api.example.org/feed#fragment", "api.example.org"),
    ("https://127.0.0.1/feed", "127.0.0.1"),
    ("https://api.example.org/a/../feed", "api.example.org"),
    ("https://api.example.org/%2e%2e/feed", "api.example.org"),
])
def test_source_endpoint_rejects_unsafe_url_shapes(endpoint, host):
    with pytest.raises(sync.RobRunSourceError):
        sync.load_source_config(enabled=True, authorized=True, endpoint=endpoint, host=host)


def test_host_allowlist_rejects_malformed_or_unrelated_host():
    for host in ("", "EXAMPLE.org", "localhost", "127.0.0.1", "api.example.org.", "bad_host.org"):
        with pytest.raises(sync.RobRunSourceError):
            sync.load_source_config(enabled=True, authorized=True,
                                    endpoint="https://api.example.org/feed", host=host)


def test_feed_normalization_is_complete_deduplicated_and_hash_stable():
    config = _config()
    first = sync._normalize_feed(_payload(), config, now=_NOW)
    second = sync._normalize_feed(_payload(), config, now=_NOW + 60)
    changed = sync._normalize_feed(_payload(content_version=2), config, now=_NOW)
    assert first[1] == _NOW
    assert first[2] == second[2]
    assert first[2] != changed[2]
    assert [row["section"] for row in first[0]] == ["collections", "database", "maps"]
    assert all(len(row["content_hash"]) == 64 for row in first[0])


def test_feed_age_is_bounded_to_24_hours_and_requires_timezone():
    config = _config()
    old = _payload(generated_at=_NOW - 24 * 3600 - 1)
    with pytest.raises(sync.RobRunSourceError, match="feed_too_old"):
        sync._normalize_feed(old, config, now=_NOW)
    future = _payload(generated_at=_NOW + 301)
    with pytest.raises(sync.RobRunSourceError, match="feed_timestamp_out_of_range"):
        sync._normalize_feed(future, config, now=_NOW)
    naive = _payload()
    naive["generated_at"] = "2027-01-15T08:00:00"
    with pytest.raises(sync.RobRunSourceError, match="timezone_missing"):
        sync._normalize_feed(naive, config, now=_NOW)


def test_feed_rejects_missing_duplicate_extra_sections_and_untrusted_links():
    config = _config()
    missing = _payload()
    missing["sections"].pop()
    with pytest.raises(sync.RobRunSourceError, match="incomplete_section_inventory"):
        sync._normalize_feed(missing, config, now=_NOW)
    duplicate = _payload()
    duplicate["sections"][2]["id"] = "collections"
    with pytest.raises(sync.RobRunSourceError, match="invalid_or_duplicate_section"):
        sync._normalize_feed(duplicate, config, now=_NOW)
    extra = _payload()
    extra["ignored"] = True
    with pytest.raises(sync.RobRunSourceError, match="invalid_feed_shape"):
        sync._normalize_feed(extra, config, now=_NOW)
    bad_link = _payload()
    bad_link["sections"][0]["source_url"] = "https://evil.example/rob-run/collections"
    with pytest.raises(sync.RobRunSourceError, match="source_link_outside_allowlist"):
        sync._normalize_feed(bad_link, config, now=_NOW)
    long_link = _payload()
    long_link["sections"][0]["source_url"] = "https://docs.example.org/" + "a" * 600
    with pytest.raises(sync.RobRunSourceError, match="invalid_source_link"):
        sync._normalize_feed(long_link, config, now=_NOW)


def test_feed_rejects_unbounded_text_controls_and_invalid_titles():
    config = _config()
    for field, value in (("content", "x" * 30_001), ("content", "unsafe\x00text"),
                         ("content", "unsafe\x01text"), ("title", " ")):
        payload = _payload()
        payload["sections"][0][field] = value
        with pytest.raises(sync.RobRunSourceError):
            sync._normalize_feed(payload, config, now=_NOW)


def test_duplicate_json_keys_are_rejected():
    with pytest.raises(ValueError, match="duplicate_json_key"):
        json.loads('{"schema_version":1,"schema_version":1}', object_pairs_hook=sync._unique_json_object)


class _FakeContent:
    def __init__(self, chunks):
        self.chunks = chunks

    async def iter_chunked(self, size):
        for chunk in self.chunks:
            yield chunk


class _FakeResponse:
    status = 200
    content_type = "application/json"
    headers = {"Content-Encoding": "identity"}
    content_length = None

    def __init__(self, chunks):
        self.content = _FakeContent(chunks)


@pytest.mark.asyncio
async def test_response_reader_accepts_bounded_json_and_rejects_chunked_overflow():
    source = _FakeResponse([b'{"ok":', b"true}"])
    assert await sync._read_bounded_json(source, max_bytes=32) == {"ok": True}
    huge = _FakeResponse([b"{" + b" " * 40 + b"}"])
    with pytest.raises(sync.RobRunSourceError, match="response_too_large"):
        await sync._read_bounded_json(huge, max_bytes=32)
    wrong_type = _FakeResponse([b"{}"])
    wrong_type.content_type = "text/html"
    with pytest.raises(sync.RobRunSourceError, match="unexpected_response_type"):
        await sync._read_bounded_json(wrong_type, max_bytes=32)


class _Resolver:
    async def resolve(self, host, port, family):
        return [{"host": "127.0.0.1"}]

    async def close(self):
        pass


@pytest.mark.asyncio
async def test_pinned_resolver_rejects_other_host_and_private_dns():
    resolver = sync._ApprovedHostResolver("api.example.org")
    resolver._inner = _Resolver()
    with pytest.raises(sync.RobRunSourceError, match="unexpected_source_destination"):
        await resolver.resolve("evil.example.org", 443)
    with pytest.raises(sync.RobRunSourceError, match="unsafe_source_dns"):
        await resolver.resolve("api.example.org", 443)
    await resolver.close()
