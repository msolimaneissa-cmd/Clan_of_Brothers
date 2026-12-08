"""Offline tests for bounded response and DNS policy; never resolve real hosts."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import safe_source_fetch as source


class BytesContent:
    def __init__(self, parts):
        self.parts = parts

    async def iter_chunked(self, _size):
        for part in self.parts:
            yield part


def response(parts, *, status=200, content_type='application/json', headers=None, size=None):
    return SimpleNamespace(status=status, headers=headers or {}, content_type=content_type,
                           content_length=size, content=BytesContent(parts))


class SafeSourceFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_approved_dns_addresses_only(self):
        inner = SimpleNamespace(resolve=AsyncMock(return_value=[{'host': '1.1.1.1'}]), close=AsyncMock())
        resolver = source.PublicAddressResolver(inner)
        self.assertEqual(await resolver.resolve('www.gamerpower.com', 443), [{'host': '1.1.1.1'}])
        for host, port in [('other.example', 443), ('www.gamerpower.com', 80)]:
            with self.assertRaises(source.SourceFetchError):
                await resolver.resolve(host, port)
        for ip in ['127.0.0.1', '10.1.1.1', '169.254.169.254', '::1', '::ffff:1.1.1.1']:
            inner.resolve.return_value = [{'host': ip}]
            with self.assertRaises(source.SourceFetchError):
                await resolver.resolve('www.gamerpower.com', 443)
        await resolver.close()
        inner.close.assert_awaited_once()

    async def test_dns_mixed_public_and_private_fails_closed(self):
        inner = SimpleNamespace(resolve=AsyncMock(return_value=[{'host': '1.1.1.1'}, {'host': '127.0.0.1'}]),
                                close=AsyncMock())
        with self.assertRaises(source.SourceFetchError):
            await source.PublicAddressResolver(inner).resolve('www.gamerpower.com', 443)

    async def test_valid_bounded_json_and_untrusted_shapes(self):
        self.assertEqual(await source._read_response(response([b'[{"id":1}]'])), [{'id': 1}])
        for body in (b'{}', b'null', b'not-json', b'[' + b'0,' * 501 + b'0]'):
            with self.assertRaises(source.SourceFetchError):
                await source._read_response(response([body]))

    async def test_redirect_encoding_content_type_and_size_fail_closed(self):
        cases = [response([b'[]'], status=302), response([b'[]'], content_type='text/html'),
                 response([b'[]'], headers={'Content-Encoding': 'gzip'}),
                 response([b'[]'], size=source._MAX_BODY + 1),
                 response([b'x' * source._MAX_BODY, b'x'])]
        for item in cases:
            with self.assertRaises(source.SourceFetchError):
                await source._read_response(item)

    async def test_fetch_uses_fixed_endpoint_no_redirect_proxy_or_decompression(self):
        from unittest.mock import MagicMock, patch
        response_context = MagicMock()
        response_context.__aenter__ = AsyncMock(return_value=response([b'[]']))
        response_context.__aexit__ = AsyncMock(return_value=None)
        session = MagicMock()
        session.get.return_value = response_context
        session_context = MagicMock()
        session_context.__aenter__ = AsyncMock(return_value=session)
        session_context.__aexit__ = AsyncMock(return_value=None)
        resolver = SimpleNamespace(close=AsyncMock())
        with (patch.object(source, 'PublicAddressResolver', return_value=resolver),
              patch.object(source.aiohttp, 'TCPConnector') as connector,
              patch.object(source.aiohttp, 'ClientSession', return_value=session_context) as session_factory):
            self.assertEqual(await source.fetch_gamerpower(), [])
        session.get.assert_called_once_with(source._ENDPOINT, allow_redirects=False)
        self.assertFalse(session_factory.call_args.kwargs['trust_env'])
        self.assertFalse(session_factory.call_args.kwargs['auto_decompress'])
        self.assertFalse(connector.call_args.kwargs['use_dns_cache'])
        resolver.close.assert_awaited_once()

    async def test_fetch_closes_resolver_on_bad_response(self):
        from unittest.mock import MagicMock, patch
        response_context = MagicMock()
        response_context.__aenter__ = AsyncMock(return_value=response([b'{}'], status=301))
        response_context.__aexit__ = AsyncMock(return_value=None)
        session = MagicMock()
        session.get.return_value = response_context
        session_context = MagicMock()
        session_context.__aenter__ = AsyncMock(return_value=session)
        session_context.__aexit__ = AsyncMock(return_value=None)
        resolver = SimpleNamespace(close=AsyncMock())
        with (patch.object(source, 'PublicAddressResolver', return_value=resolver),
              patch.object(source.aiohttp, 'TCPConnector'),
              patch.object(source.aiohttp, 'ClientSession', return_value=session_context),
              self.assertRaises(source.SourceFetchError)):
            await source.fetch_gamerpower()
        resolver.close.assert_awaited_once()

    def test_candidate_summary_rejects_unknown_expiry_dlc_and_duplicate(self):
        from datetime import UTC, datetime
        now = datetime(2030, 1, 1, tzinfo=UTC)
        valid = {'id': 123, 'title': 'Free game', 'type': 'Game', 'status': 'Active',
                 'end_date': '2030-01-02T00:00:00Z',
                 'gamerpower_url': 'https://www.gamerpower.com/giveaway/123',
                 'store_url': 'https://store.steampowered.com/app/123/'}
        rows = [valid, valid.copy(), {**valid, 'id': 124, 'end_date': 'N/A'},
                {**valid, 'id': 125, 'type': 'DLC'}, None]
        self.assertEqual(source.summarize_candidates(rows, now=now), (1, 4))

    async def test_news_resolver_rejects_other_host_and_mixed_addresses(self):
        inner = SimpleNamespace(resolve=AsyncMock(return_value=[{'host': '1.1.1.1'}]), close=AsyncMock())
        resolver = source.PublicAddressResolver(inner, host=source._NEWS_HOST)
        self.assertEqual(await resolver.resolve(source._NEWS_HOST, 443), [{'host': '1.1.1.1'}])
        with self.assertRaises(source.SourceFetchError):
            await resolver.resolve(source._HOST, 443)
        inner.resolve.return_value = [{'host': '1.1.1.1'}, {'host': '10.0.0.1'}]
        with self.assertRaises(source.SourceFetchError):
            await resolver.resolve(source._NEWS_HOST, 443)
        with self.assertRaises(ValueError):
            source.PublicAddressResolver(inner, host='evil.example')

    async def test_news_fetch_uses_fixed_endpoint_and_no_network_escape(self):
        from unittest.mock import MagicMock, patch
        response_context = MagicMock()
        response_context.__aenter__ = AsyncMock(return_value=response([b'{"appnews":{"appid":730,"newsitems":[]}}']))
        response_context.__aexit__ = AsyncMock(return_value=None)
        session = MagicMock()
        session.get.return_value = response_context
        session_context = MagicMock()
        session_context.__aenter__ = AsyncMock(return_value=session)
        session_context.__aexit__ = AsyncMock(return_value=None)
        resolver = SimpleNamespace(close=AsyncMock())
        with (patch.object(source, 'PublicAddressResolver', return_value=resolver) as resolver_factory,
              patch.object(source.aiohttp, 'TCPConnector') as connector,
              patch.object(source.aiohttp, 'ClientSession', return_value=session_context) as factory):
            self.assertEqual((await source.fetch_steam_news())['appnews']['newsitems'], [])
        resolver_factory.assert_called_once_with(host=source._NEWS_HOST)
        session.get.assert_called_once_with(source._NEWS_ENDPOINT, allow_redirects=False)
        self.assertFalse(factory.call_args.kwargs['trust_env'])
        self.assertFalse(factory.call_args.kwargs['auto_decompress'])
        self.assertFalse(connector.call_args.kwargs['use_dns_cache'])
        resolver.close.assert_awaited_once()

    async def test_news_response_rejects_redirects_compression_and_oversize(self):
        for item in (response([b'{}'], status=302), response([b'{}'], headers={'Content-Encoding': 'gzip'}),
                     response([b'x' * source._MAX_BODY, b'x']), response([b'[]'])):
            with self.subTest(status=item.status), self.assertRaises(source.SourceFetchError):
                await source._read_response(item, news=True)

    def test_news_counts_recent_local_links_without_returning_content(self):
        now = 1893456000
        row = {'gid': '123', 'title': 'A synthetic update', 'date': now - 60, 'appid': 730,
               'is_external_url': False, 'url': 'https://store.steampowered.com/news/app/730/view/123',
               'contents': 'synthetic private body should not be returned'}
        rows = [row, row.copy(), {**row, 'gid': '124', 'is_external_url': True},
                {**row, 'gid': '125', 'date': now + 1}, {**row, 'gid': '126', 'date': now - 31*86400},
                {**row, 'gid': '127', 'url': 'https://evil.example/'},
                {**row, 'gid': '128', 'appid': 440}, {**row, 'gid': '129', 'title': 'fake\u202etitle'}, None]
        result = source.summarize_steam_news({'appnews': {'appid': 730, 'newsitems': rows}}, now=now)
        self.assertEqual(result, (1, 8))
        self.assertNotIn('synthetic', str(result))

    def test_news_rejects_invalid_shapes_wrong_app_or_oversized(self):
        for payload in ({}, {'appnews': []}, {'appnews': {'appid': 440, 'newsitems': []}},
                        {'appnews': {'appid': 730.0, 'newsitems': []}},
                        {'appnews': {'appid': 730, 'newsitems': [None] * 21}}):
            with self.subTest(payload=str(payload)[:40]), self.assertRaises(source.SourceFetchError):
                source.summarize_steam_news(payload, now=1893456000)

    async def test_duplicate_json_keys_and_news_fetch_error_are_rejected(self):
        from unittest.mock import MagicMock, patch
        with self.assertRaises(source.SourceFetchError):
            await source._read_response(response([b'{"appnews":{},"appnews":{}}']), news=True)
        response_context = MagicMock()
        response_context.__aenter__ = AsyncMock(return_value=response([b'{}'], status=301))
        response_context.__aexit__ = AsyncMock(return_value=None)
        session = MagicMock()
        session.get.return_value = response_context
        session_context = MagicMock()
        session_context.__aenter__ = AsyncMock(return_value=session)
        session_context.__aexit__ = AsyncMock(return_value=None)
        resolver = SimpleNamespace(close=AsyncMock())
        with (patch.object(source, 'PublicAddressResolver', return_value=resolver),
              patch.object(source.aiohttp, 'TCPConnector'),
              patch.object(source.aiohttp, 'ClientSession', return_value=session_context),
              self.assertRaises(source.SourceFetchError)):
            await source.fetch_steam_news()
        resolver.close.assert_awaited_once()


class GamerPowerCandidateTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def offer(**updates):
        row = {'id': 123, 'title': 'Free game', 'type': 'game', 'status': 'active',
               'end_date': '2030-01-02T00:00:00Z',
               'gamerpower_url': 'https://www.gamerpower.com/giveaway/123',
               'store_url': 'https://store.steampowered.com/app/123/'}
        return {**row, **updates}

    async def test_direct_candidates_are_deduplicated_and_nonclaimable_rows_skipped(self):
        from datetime import UTC, datetime

        now = datetime(2030, 1, 1, tzinfo=UTC)
        rows = [self.offer(), self.offer(), self.offer(id=124, title='Free-to-play game'),
                self.offer(id=125, title='Game trial'), self.offer(id=126, title='Game DLC'),
                self.offer(id=127, title='Free weekend'), self.offer(id=128, end_date='N/A'),
                self.offer(id=129, type='dlc'), self.offer(id=True),
                self.offer(id=130, gamerpower_url='https://www.gamerpower.com/api/giveaways')]
        result = await source.gamerpower_candidates(rows, now=now)
        self.assertEqual([row['external_id'] for row in result], ['123'])
        self.assertEqual(result[0]['store_url'], 'https://store.steampowered.com/app/123/')

    async def test_indirect_link_reads_gamerpower_html_but_never_requests_store_url(self):
        from datetime import UTC, datetime
        from unittest.mock import MagicMock, patch

        now = datetime(2030, 1, 1, tzinfo=UTC)
        open_url = 'https://www.gamerpower.com/open/123'
        html = b'<p>Status: Active. Ends: 2030-01-02 00:00:00 UTC. Claim on the official store: https://store.steampowered.com/app/123/ today</p>'
        html_context = MagicMock()
        html_context.__aenter__ = AsyncMock(return_value=response(
            [html], content_type='text/html', size=len(html)))
        html_context.__aexit__ = AsyncMock()
        session = MagicMock()
        session.get.return_value = html_context
        session_context = MagicMock()
        session_context.__aenter__ = AsyncMock(return_value=session)
        session_context.__aexit__ = AsyncMock()
        resolver = SimpleNamespace(close=AsyncMock())
        with (patch.object(source, 'PublicAddressResolver', return_value=resolver) as resolver_factory,
              patch.object(source.aiohttp, 'TCPConnector') as connector,
              patch.object(source.aiohttp, 'ClientSession', return_value=session_context) as factory):
            result = await source.gamerpower_candidates(
                [self.offer(store_url=None, open_giveaway_url=open_url)], now=now)
        self.assertEqual(result[0]['store_url'], 'https://store.steampowered.com/app/123/')
        resolver_factory.assert_called_once_with(host=source._HOST)
        session.get.assert_called_once_with(open_url, allow_redirects=False)
        self.assertFalse(connector.call_args.kwargs['use_dns_cache'])
        self.assertFalse(factory.call_args.kwargs['trust_env'])
        self.assertFalse(factory.call_args.kwargs['auto_decompress'])
        resolver.close.assert_awaited_once()

    async def test_indirect_resolution_is_capped(self):
        from datetime import UTC, datetime
        from unittest.mock import MagicMock, patch

        rows = [self.offer(id=f'offer-{index}', store_url=None,
                           open_giveaway_url=f'https://www.gamerpower.com/open/{index}')
                for index in range(source._MAX_GAMERPOWER_RESOLVES + 2)]
        resolver = SimpleNamespace(close=AsyncMock())
        session_context = MagicMock()
        session_context.__aenter__ = AsyncMock(return_value=SimpleNamespace())
        session_context.__aexit__ = AsyncMock()
        with (patch.object(source, 'PublicAddressResolver', return_value=resolver),
              patch.object(source.aiohttp, 'TCPConnector'),
              patch.object(source.aiohttp, 'ClientSession', return_value=session_context),
              patch.object(source, '_resolve_gamerpower_store_url', new=AsyncMock(return_value=None)) as resolve):
            result = await source.gamerpower_candidates(
                rows, now=datetime(2030, 1, 1, tzinfo=UTC))
        self.assertEqual(result, [])
        self.assertEqual(resolve.await_count, source._MAX_GAMERPOWER_RESOLVES)
        resolver.close.assert_awaited_once()


class EpicFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_fixed_official_host_and_public_addresses(self):
        inner = SimpleNamespace(resolve=AsyncMock(return_value=[{'host': '1.1.1.1'}]), close=AsyncMock())
        resolver = source.PublicAddressResolver(inner, host=source._EPIC_HOST)
        await resolver.resolve(source._EPIC_HOST, 443)
        with self.assertRaises(source.SourceFetchError):
            await resolver.resolve('evil.example', 443)
        inner.resolve.return_value = [{'host': '127.0.0.1'}]
        with self.assertRaises(source.SourceFetchError):
            await resolver.resolve(source._EPIC_HOST, 443)

    async def test_epic_fetch_security_options_and_shape(self):
        from unittest.mock import MagicMock, patch
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response([b'{"data":{}}']))
        context.__aexit__ = AsyncMock()
        session = MagicMock()
        session.get.return_value = context
        session_context = MagicMock()
        session_context.__aenter__ = AsyncMock(return_value=session)
        session_context.__aexit__ = AsyncMock()
        resolver = SimpleNamespace(close=AsyncMock())
        with (patch.object(source, 'PublicAddressResolver', return_value=resolver) as factory,
              patch.object(source.aiohttp, 'TCPConnector') as connector,
              patch.object(source.aiohttp, 'ClientSession', return_value=session_context) as client):
            self.assertEqual(await source.fetch_epic_promotions(), {'data': {}})
        factory.assert_called_once_with(host=source._EPIC_HOST)
        session.get.assert_called_once_with(source._EPIC_ENDPOINT, allow_redirects=False)
        self.assertFalse(client.call_args.kwargs['trust_env'])
        self.assertFalse(client.call_args.kwargs['auto_decompress'])
        self.assertFalse(connector.call_args.kwargs['use_dns_cache'])
        resolver.close.assert_awaited_once()
        with self.assertRaises(source.SourceFetchError):
            await source._read_response(response([b'[]']), news=True)


class DynamicSteamEndpointTests(unittest.IsolatedAsyncioTestCase):
    def test_numeric_app_id_only(self):
        self.assertEqual(source.steam_news_app_endpoint(123),
                         'https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?appid=123&count=20&maxlength=1')
        for invalid in (True, False, 0, -1, 2**32, '123', '123&count=999', 'https://evil.example/', None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                source.steam_news_app_endpoint(invalid)

    async def test_invalid_id_rejected_before_network(self):
        from unittest.mock import patch
        with patch.object(source, 'PublicAddressResolver') as resolver:
            with self.assertRaises(ValueError):
                await source.fetch_steam_news_app('123')
            resolver.assert_not_called()


class OfficialStoreFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_store_hosts_reject_other_hosts_and_private_addresses(self):
        for host in (source._STEAM_STORE_HOST, source._GOG_CATALOG_HOST):
            inner = SimpleNamespace(resolve=AsyncMock(return_value=[{'host': '1.1.1.1'}]), close=AsyncMock())
            resolver = source.PublicAddressResolver(inner, host=host)
            await resolver.resolve(host, 443)
            with self.assertRaises(source.SourceFetchError):
                await resolver.resolve('evil.example', 443)
            inner.resolve.return_value = [{'host': '127.0.0.1'}]
            with self.assertRaises(source.SourceFetchError):
                await resolver.resolve(host, 443)

    async def test_fixed_store_endpoints_and_invalid_app_id(self):
        from unittest.mock import patch
        with patch.object(source, '_fetch_store_object', new=AsyncMock(return_value={})) as fetch:
            await source.fetch_steam_store_app(123)
            fetch.assert_awaited_with(source._STEAM_STORE_HOST,
                                      'https://store.steampowered.com/api/appdetails?appids=123&cc=US&l=english')
            await source.fetch_gog_free_catalog()
            fetch.assert_awaited_with(source._GOG_CATALOG_HOST, source._GOG_CATALOG_ENDPOINT)
            before = fetch.await_count
            for bad in (True, 0, -1, '123&cc=bad', 2**32):
                with self.assertRaises(ValueError):
                    await source.fetch_steam_store_app(bad)
            self.assertEqual(fetch.await_count, before)

    async def test_store_fetch_no_redirect_proxy_decompression_and_closes_resolver(self):
        from unittest.mock import MagicMock, patch
        context = MagicMock()
        context.__aenter__ = AsyncMock(return_value=response([b'{}']))
        context.__aexit__ = AsyncMock()
        session = MagicMock()
        session.get.return_value = context
        session_cm = MagicMock()
        session_cm.__aenter__ = AsyncMock(return_value=session)
        session_cm.__aexit__ = AsyncMock()
        resolver = SimpleNamespace(close=AsyncMock())
        with (patch.object(source, 'PublicAddressResolver', return_value=resolver),
              patch.object(source.aiohttp, 'TCPConnector') as connector,
              patch.object(source.aiohttp, 'ClientSession', return_value=session_cm) as client):
            await source.fetch_gog_free_catalog()
        session.get.assert_called_once_with(source._GOG_CATALOG_ENDPOINT, allow_redirects=False)
        self.assertFalse(client.call_args.kwargs['trust_env'])
        self.assertFalse(client.call_args.kwargs['auto_decompress'])
        self.assertFalse(connector.call_args.kwargs['use_dns_cache'])
        resolver.close.assert_awaited_once()
