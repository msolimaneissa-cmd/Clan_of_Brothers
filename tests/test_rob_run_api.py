"""MetaForge's documented ROB RUN API transport stays cached, bounded and schema-neutral."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch

import discord
import pytest

import rob_run_api as api
from cogs import rob_run


def test_only_documented_endpoints_and_validated_server_history_paths_are_buildable():
    expected = {
        "players": "players", "servers": "servers", "items": "items",
        "weapons": "weapons", "heists": "heists", "shipments": "shipments",
        "realm": "realm",
    }
    for endpoint, path in expected.items():
        built, _spec = api.endpoint_path(endpoint)
        assert built == path
    path, _spec = api.endpoint_path("server-history", region="eu-west", server_id="12345")
    assert path == "servers/eu-west/12345/history"

    for endpoint in ("../items", "collections", "players?x=y", "https://attacker.invalid"):
        with pytest.raises(api.RobRunApiError):
            api.endpoint_path(endpoint)
    for region, server_id in (("../../evil", "1"), ("eu", "../1"), ("eu", "id/next")):
        with pytest.raises(api.RobRunApiError):
            api.endpoint_path("server-history", region=region, server_id=server_id)
    with pytest.raises(api.RobRunApiError):
        api.endpoint_path("server-history", region="eu", server_id=None)


def test_json_pager_is_schema_neutral_searchable_and_neutralizes_code_fences():
    payload = {
        "items": [
            {"name": "Field Ration", "description": "portable food", "image": "https://static.metaforge.app/i.png"},
            {"name": "Nightfall Knife", "description": "sharp `text`"},
        ],
        "meta": {"count": 2},
    }
    pages = api.json_pages(payload)
    assert len(pages) == 1
    assert '"image"' in pages[0]
    assert "\\u0060" in pages[0]
    assert "https://static.metaforge.app/i.png" in pages[0]
    assert api.json_pages(payload, query="field ration")
    assert api.json_pages(payload, query="missing item") == ()
    assert "\\u202e" in api.json_pages({"name": "safe\u202eunsafe"})[0]
    long_pages = api.json_pages({"value": "x" * 7_000})
    assert len(long_pages) > 1
    assert all(len(page) <= api.MAX_RENDER_CHARS for page in long_pages)


def test_discord_api_output_keeps_attribution_on_each_private_page():
    result = api.ApiResult(
        payload={"items": ["example"]}, fetched_at=1_800_000_000,
        stale=True, age_seconds=3_600, cache_hit=True,
    )
    pages = api.json_pages(result.payload)
    embed = rob_run.rob_run_api_embed("items", pages, 0, result)
    assert "MetaForge API" in embed.title
    assert "قديمة" in embed.description
    assert f"({api.ATTRIBUTION_URL})" in embed.fields[0].value
    assert f"({api.API_DOCS_URL})" in embed.fields[0].value
    view = rob_run.RobRunApiView(123, "items", pages, result)
    assert view.timeout == 300
    assert any(
        isinstance(child, discord.ui.Button)
        and child.style == discord.ButtonStyle.link
        and child.url == api.ATTRIBUTION_URL
        for child in view.children
    )


def test_slash_command_uses_cached_client_and_returns_private_attributed_pages():
    class _StubApi:
        async def fetch(self, endpoint, **kwargs):
            assert endpoint == "items"
            assert kwargs == {"region": None, "server_id": None}
            return api.ApiResult(
                payload={"items": [{"name": "Field Ration", "count": 1}]},
                fetched_at=1_800_000_000, stale=False, age_seconds=0, cache_hit=False,
            )

    class _Response:
        def __init__(self):
            self.deferred = None
            self.edited = None

        async def defer(self, **kwargs):
            self.deferred = kwargs

    class _Interaction:
        def __init__(self):
            self.user = SimpleNamespace(id=99)
            self.response = _Response()

        async def edit_original_response(self, **kwargs):
            self.edited = kwargs

    async def run():
        interaction = _Interaction()
        cog = rob_run.RobRun(api_client=_StubApi())
        command = rob_run.RobRun.rob.get_command("api")
        await command.callback(
            cog, interaction, discord.app_commands.Choice(name="Items", value="items"),
            search="Field Ration", region=None, server_id=None,
        )
        assert interaction.response.deferred == {"ephemeral": True, "thinking": True}
        assert interaction.edited["view"].owner_id == 99
        assert "Field Ration" in interaction.edited["embed"].description
        assert f"({api.ATTRIBUTION_URL})" in interaction.edited["embed"].fields[0].value
        assert interaction.edited["allowed_mentions"].everyone is False

    asyncio.run(run())


def test_cache_is_per_endpoint_and_coalesces_concurrent_calls():
    async def run():
        client = api.MetaForgeRobRunApi()
        calls = []
        gate = asyncio.Event()

        async def fake_fetch(path):
            calls.append(path)
            await gate.wait()
            return {"path": path}

        client._fetch_json = fake_fetch
        first = asyncio.create_task(client.fetch("items"))
        second = asyncio.create_task(client.fetch("items"))
        await asyncio.sleep(0)
        gate.set()
        result_one, result_two = await asyncio.gather(first, second)
        assert calls == ["items"]
        assert result_one.payload == {"path": "items"}
        assert result_two.payload == {"path": "items"}
        assert result_two.cache_hit is True
        assert not result_two.stale
        await client.fetch("weapons")
        assert calls == ["items", "weapons"]

    asyncio.run(run())


def test_expired_cache_is_marked_stale_on_fetch_failure_but_not_returned_indefinitely():
    async def run():
        client = api.MetaForgeRobRunApi()

        async def fake_success(_path):
            return {"items": ["cached"]}

        client._fetch_json = fake_success
        fresh = await client.fetch("items")
        cached = client._cache["items"]
        client._cache["items"] = api._CacheEntry(
            payload=cached.payload, fetched_at=cached.fetched_at,
            stored_monotonic=time.monotonic() - cached.cache_seconds - 1,
            cache_seconds=cached.cache_seconds, max_stale_seconds=cached.max_stale_seconds,
        )

        async def fail(_path):
            raise api.RobRunApiError("api_request_failed")

        client._fetch_json = fail
        stale = await client.fetch("items")
        assert stale.payload == fresh.payload and stale.stale

        too_old = client._cache["items"]
        client._cache["items"] = api._CacheEntry(
            payload=too_old.payload, fetched_at=too_old.fetched_at,
            stored_monotonic=time.monotonic() - too_old.max_stale_seconds - 1,
            cache_seconds=too_old.cache_seconds, max_stale_seconds=too_old.max_stale_seconds,
        )
        with pytest.raises(api.RobRunApiError, match="api_request_failed"):
            await client.fetch("items")

    asyncio.run(run())


class _FakeContent:
    def __init__(self, body):
        self.body = body

    async def iter_chunked(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start:start + size]


class _FakeResponse:
    def __init__(self, body, *, status=200, content_type="application/json", headers=None,
                 content_length=None):
        self.body = body
        self.status = status
        self.content_type = content_type
        self.headers = headers or {}
        self.content_length = len(body) if content_length is None else content_length
        self.content = _FakeContent(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _FakeSession:
    requests = []
    response = _FakeResponse(b'{"items":[{"name":"Example"}]}')
    init_kwargs = None

    def __init__(self, **kwargs):
        type(self).init_kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    def get(self, url, **kwargs):
        type(self).requests.append((url, kwargs))
        return type(self).response


class _FakeConnector:
    def __init__(self, **kwargs):
        self.kwargs = kwargs



def test_transport_uses_fixed_host_user_agent_identity_json_no_redirects_and_no_api_key():
    async def run():
        _FakeSession.requests = []
        _FakeSession.response = _FakeResponse(b'{"items":[{"name":"Example"}]}')
        client = api.MetaForgeRobRunApi()
        with (patch.object(api.aiohttp, "ClientSession", _FakeSession),
              patch.object(api.aiohttp, "TCPConnector", _FakeConnector)):
            payload = await client._fetch_json("items")
        assert payload == {"items": [{"name": "Example"}]}
        url, options = _FakeSession.requests[0]
        assert url == "https://metaforge.app/api/rob-run/items"
        assert options == {"allow_redirects": False, "ssl": True}
        headers = _FakeSession.init_kwargs["headers"]
        assert headers["User-Agent"] == "Clan of Brothers Discord Bot"
        assert headers["Accept"] == "application/json"
        assert headers["Accept-Encoding"] == "identity"
        assert "X-API-Key" not in headers
        assert _FakeSession.init_kwargs["trust_env"] is False
        assert _FakeSession.init_kwargs["auto_decompress"] is False

    asyncio.run(run())


def test_transport_rejects_non_json_oversized_and_rate_limited_responses():
    async def run():
        client = api.MetaForgeRobRunApi()
        _FakeSession.requests = []
        with (patch.object(api.aiohttp, "ClientSession", _FakeSession),
              patch.object(api.aiohttp, "TCPConnector", _FakeConnector)):
            _FakeSession.response = _FakeResponse(b"<html>no</html>", content_type="text/html")
            with pytest.raises(api.RobRunApiError, match="api_unexpected_response_type"):
                await client._fetch_json("items")

            _FakeSession.response = _FakeResponse(
                b"{}", content_length=api.MAX_RESPONSE_BYTES + 1)
            with pytest.raises(api.RobRunApiError, match="api_response_too_large"):
                await client._fetch_json("items")

            _FakeSession.response = _FakeResponse(b'{"id":1,"id":2}')
            with pytest.raises(api.RobRunApiError, match="api_invalid_json"):
                await client._fetch_json("items")

            _FakeSession.response = _FakeResponse(b'{"value":NaN}')
            with pytest.raises(api.RobRunApiError, match="api_invalid_json"):
                await client._fetch_json("items")

            _FakeSession.response = _FakeResponse(b'{"value":1e999}')
            with pytest.raises(api.RobRunApiError, match="api_invalid_json"):
                await client._fetch_json("items")

            _FakeSession.response = _FakeResponse(b"{}", status=429, headers={"Retry-After": "30"})
            with pytest.raises(api.RobRunApiError, match="api_rate_limited"):
                await client._fetch_json("items")

        assert api._retry_after_seconds("30") == 30
        assert 1 <= api._retry_after_seconds("not-an-http-date") <= 60
        assert api.MAX_REQUESTS_PER_MINUTE < 20

    asyncio.run(run())
