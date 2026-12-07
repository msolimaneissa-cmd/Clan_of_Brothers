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
