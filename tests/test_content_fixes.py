"""Focused regression tests for the content audit fixes (H29/M17/M18/L17/L18/L28/L29).

Offline only: patched safe_source_fetch, synthetic SQLite migrations and Discord doubles.
"""
import asyncio
import atexit
import importlib  # Deferred until the synthetic DB path is set.
import json
import os
import re
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_dir = tempfile.TemporaryDirectory(prefix='cb-content-fixes-')
atexit.register(_dir.cleanup)
os.environ['DB_FILE'] = os.path.join(_dir.name, 'test.db')

bot = importlib.import_module('bot')
content_game_preferences = importlib.import_module('content_game_preferences')
content_outbox = importlib.import_module('content_outbox')
content_publisher = importlib.import_module('content_publisher')
guild_content_settings = importlib.import_module('guild_content_settings')
safe_source_fetch = importlib.import_module('safe_source_fetch')

discord = importlib.import_module('discord')


@pytest.fixture
def migrated_db(tmp_path):
    path = tmp_path / 'synthetic.sqlite'
    with sqlite3.connect(path) as db:
        for migration in sorted(Path('migrations').glob('phase*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == 'phase15_streamer_effect_intents.sql':
                continue
            db.executescript(migration.read_text())
    return str(path)


class FakeChannel:
    def __init__(self, guild):
        self.id = 2
        self.guild = guild
        self.messages = {}
        self.send = AsyncMock(side_effect=self._send)
        self.fetch_message = AsyncMock(side_effect=lambda mid: self.messages[mid])

    async def _send(self, *, embed, allowed_mentions):
        mid = len(self.messages) + 10
        message = SimpleNamespace(id=mid, channel=self, guild=self.guild,
                                  author=SimpleNamespace(id=7), embeds=[embed], edit=AsyncMock())
        self.messages[mid] = message
        return message

    def permissions_for(self, _):
        return SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)


def setup_news_destination(path, guild):
    guild_content_settings.configure_disabled(path, guild.id, 'steamnews-apex-legends', 2)
    guild_content_settings.set_enabled(path, guild.id, 'steamnews-apex-legends', 2, True)
    content_game_preferences.configure(path, guild.id, 'apex-legends', True)


def news(gid='123', title='Synthetic update'):
    return {'appnews': {'appid': 1172470, 'newsitems': [
        {'appid': 1172470, 'gid': gid, 'title': title, 'date': int(time.time()) - 1,
         'is_external_url': False,
         'url': f'https://store.steampowered.com/news/app/1172470/view/{gid}'}]}}


def _setup_destination_patch():
    return patch.object(discord, 'TextChannel', FakeChannel)


# ══════════════════ H29: legacy GamerPower fetch routes through safe_source_fetch ══════════════════

def _gamerpower_offer(offer_id, *, with_store=True):
    offer = {
        'id': str(offer_id),
        'title': f'Free game {offer_id}',
        'type': 'Game',
        'status': 'Active',
        'description': 'A limited-time game giveaway.',
        'platforms': 'PC',
        'published_date': '2026-12-03 12:00:00',
        'end_date': '2027-12-03 23:59:00',
        'gamerpower_url': f'https://www.gamerpower.com/free-game-{offer_id}',
    }
    if with_store:
        offer['store_url'] = f'https://store.steampowered.com/app/{offer_id}/free-game-{offer_id}/'
    else:
        offer['open_giveaway_url'] = f'https://www.gamerpower.com/open/free-game-{offer_id}'
    return offer


def test_legacy_gamerpower_fetch_uses_safe_source_fetch_without_raw_sessions():
    async def run():
        offers = [_gamerpower_offer(401), _gamerpower_offer(402)]
        with (patch.object(safe_source_fetch, 'fetch_gamerpower',
                           new=AsyncMock(return_value=offers)) as guarded_fetch,
              patch.object(bot.aiohttp, 'ClientSession', MagicMock()) as raw_session,
              patch.object(bot.aiohttp, 'TCPConnector', MagicMock()) as raw_connector):
            fetched = await bot._fetch_free_game_offers()
        # الجلب الأساسي يتم حصريًا عبر المسار المقيّد؛ لا جلسة aiohttp خام إطلاقًا
        # (سياسة منع التحويلات وسقف الحجم مسؤولية safe_source_fetch الآن).
        guarded_fetch.assert_awaited_once_with()
        raw_session.assert_not_called()
        raw_connector.assert_not_called()
        assert fetched == offers
    asyncio.run(run())


def test_legacy_gamerpower_fetch_keeps_guarded_error_contract_for_callers():
    async def run():
        with patch.object(safe_source_fetch, 'fetch_gamerpower',
                          new=AsyncMock(side_effect=safe_source_fetch.SourceFetchError('synthetic'))):
            with pytest.raises(safe_source_fetch.SourceFetchError):
                await bot._fetch_free_game_offers()
    asyncio.run(run())


def test_gamerpower_resolver_read_is_capped_mid_stream():
    class _FakeResponse:
        status = 200
        headers = {}
        content_type = 'text/html'

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def iter_chunked(self, _size):
            for _ in range(3):
                yield b'a' * 100_000

    class _FakeSession:
        def get(self, _url, *, allow_redirects):
            assert allow_redirects is False
            return _FakeResponse()

    resolved = asyncio.run(
        bot._resolve_gamerpower_store_url(_FakeSession(), 'https://www.gamerpower.com/open/big-page'))
    assert resolved is None


# ══════════════════ M17 (1): no redundant re-edit when the content matches exactly ══════════════════

def test_publish_cycle_skips_edit_when_recorded_content_is_identical(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        setup_news_destination(migrated_db, guild)
        with (_setup_destination_patch(),
              patch.object(safe_source_fetch, 'fetch_steam_news',
                           new=AsyncMock(return_value=news())) as fetch):
            await content_publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
            assert content_outbox.get(migrated_db, 1, 'steamnews-apex-legends', '123')[1] == 'sent'
            message = next(iter(channel.messages.values()))
            await content_publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        assert fetch.await_count == 2
        # الرسالة ما تزال تُجلب للتحقق، لكن المحتوى متطابق تمامًا → لا إعادة تعديل.
        channel.fetch_message.assert_awaited()
        message.edit.assert_not_awaited()
        assert message.embeds[0].footer.text.startswith('CB-CONTENT-V1|')
    asyncio.run(run())


def test_publish_cycle_still_edits_when_recorded_content_differs(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        setup_news_destination(migrated_db, guild)
        with (_setup_destination_patch(),
              patch.object(safe_source_fetch, 'fetch_steam_news',
                           side_effect=[news(title='First title'), news(title='A changed headline')])):
            await content_publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
            message = next(iter(channel.messages.values()))
            await content_publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        # اختلاف المحتوى الفعلي وحده هو ما يستدعي التعديل المُتحكّم به.
        message.edit.assert_awaited_once()
        edited = message.edit.await_args.kwargs['embed']
        assert 'A changed headline' in edited.title
        assert content_outbox.get(migrated_db, 1, 'steamnews-apex-legends', '123')[1] == 'sent'
    asyncio.run(run())


# ══════════════════ M17 (2): stale reserved intents are released after the lease ══════════════════

def test_release_stale_reserved_releases_only_expired_unsent_rows(migrated_db):
    fresh_nonce = content_outbox.reserve(migrated_db, 1, 'games', 'fresh', 2)
    content_outbox.reserve(migrated_db, 1, 'games', 'stale', 2)
    unknown_nonce = content_outbox.reserve(migrated_db, 1, 'games', 'unknown', 2)
    content_outbox.mark_unknown(migrated_db, 1, 'games', 'unknown', unknown_nonce)
    sent_nonce = content_outbox.reserve(migrated_db, 1, 'games', 'sent', 2)
    content_outbox.mark_sent(migrated_db, 1, 'games', 'sent', sent_nonce, 2, 33)
    reviewed_nonce = content_outbox.reserve(migrated_db, 1, 'games', 'reviewed', 2)
    with sqlite3.connect(migrated_db) as conn:
        aged = time.time() - 3600
        conn.execute("UPDATE content_outbox SET updated_at=? WHERE external_id IN ('stale', 'reviewed')",
                     (aged,))
        conn.execute(
            'INSERT INTO admin_reconciliation_audit'
            '(guild_id, actor_id, record_type, record_key, attempt_id, action, message_id, reason, evidence, created_at) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (1, 9, 'outbox', json.dumps(['games', 'reviewed']), reviewed_nonce, 'release', None,
             'مراجعة يدوية', 'synthetic', aged))
    # المحاولات اليدوية تُستبعد حتى لو تجاوزت المدة؛ المستخدمة/المجهولة لا تُمسّ أبدًا.
    assert content_outbox.release_stale_reserved(migrated_db) == 1
    assert content_outbox.get(migrated_db, 1, 'games', 'fresh') == (2, 'reserved', fresh_nonce, None)
    assert content_outbox.get(migrated_db, 1, 'games', 'unknown')[1] == 'unknown'
    assert content_outbox.get(migrated_db, 1, 'games', 'sent')[1] == 'sent'
    assert content_outbox.get(migrated_db, 1, 'games', 'reviewed')[1] == 'reserved'
    assert content_outbox.get(migrated_db, 1, 'games', 'stale') is None
    # النية المحرَّرة يمكن حجزها مجددًا في دورة لاحقة.
    assert content_outbox.reserve(migrated_db, 1, 'games', 'stale', 2)


def test_release_stale_reserved_validates_bounds(migrated_db):
    for kwargs in ({'older_than': 0}, {'older_than': -1}, {'older_than': True},
                   {'limit': 0}, {'limit': 2001}, {'limit': False}):
        with pytest.raises(ValueError):
            content_outbox.release_stale_reserved(migrated_db, **kwargs)
    with pytest.raises(ValueError):
        content_outbox.release_stale_reserved(':memory:')


def test_publish_cycle_releases_stale_reservations_before_claiming(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        setup_news_destination(migrated_db, guild)
        with (_setup_destination_patch(),
              patch.object(content_outbox, 'release_stale_reserved') as release,
              patch.object(safe_source_fetch, 'fetch_steam_news', new=AsyncMock(return_value=news()))):
            await content_publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        release.assert_called_once_with(migrated_db)
    asyncio.run(run())


# ══════════════════ M18: official store links require product-specific paths ══════════════════

def test_storefront_link_rejects_bare_domains_and_requires_product_paths():
    link = bot._storefront_link
    # نطاق عام بمسار فارغ → مرفوض (لا رابط واجهة متجر يُعتبر رابط منتج).
    for bare in ('https://www.humblebundle.com/', 'https://itch.io', 'https://gaming.amazon.com',
                 'https://shop.battle.net'):
        assert link(bare) is None, bare
    # مسار غير فارغ على متجر عام (لا نمط منتج موثوق له) → مقبول.
    assert link('https://www.humblebundle.com/games/deep-rock-galactic') is not None
    assert link('https://shop.battle.net/product/overwatch') is not None
    # steam: صفحة منتج /app/<digits> فقط.
    assert link('https://store.steampowered.com/app/1234/Game/') is not None
    assert link('https://store.steampowered.com/agecheck/app/1234/') is not None
    assert link('https://store.steampowered.com/sub/123') is None
    assert link('https://store.steampowered.com/bundle/123') is None
    assert link('https://store.steampowered.com/search/?term=game') is None
    # epic: صفحة منتج /p/<slug> فقط.
    assert link('https://store.epicgames.com/en-US/p/slug-game') is not None
    assert link('https://store.epicgames.com/p/slug-game') is not None
    assert link('https://store.epicgames.com/en-US/b/bundle-slug') is None
    assert link('https://store.epicgames.com/en-US/') is None
    # gog: نمط /game/<slug> كما هو.
    assert link('https://www.gog.com/game/slug') is not None
    assert link('https://www.gog.com/en/game/slug') is not None
    # query/fragment مستبعدة من مطابقة المسار نفسها.
    assert link('https://store.steampowered.com/app/1234/Game/?l=english#top') is not None
    assert link('http://store.steampowered.com/app/1234/') is None


def test_gamerpower_link_requires_the_exact_pinned_host():
    link = bot._gamerpower_link
    assert link('https://www.gamerpower.com/giveaway/offer-1') is not None
    assert link('https://www.gamerpower.com/open/free-game-2') is not None
    # L28: لا نطاق جذري ولا نطاقات فرعية — نفس سياسة safe_source_fetch بالمضيف المطابق تمامًا.
    assert link('https://gamerpower.com/giveaway/offer-1') is None
    assert link('https://gg.gamerpower.com/giveaway/offer-1') is None
    assert link('https://www.gamerpower.com/giveaway/x#frag') is None
    assert link('https://www.gamerpower.com/n-a') is None


# ══════════════════ L17 (1): CS2 news preview is gated by the same server opt-in ══════════════════

def _preview_interaction():
    return SimpleNamespace(guild=SimpleNamespace(id=1),
                           response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
                           followup=SimpleNamespace(send=AsyncMock()))


def test_cs2_news_preview_requires_server_selection_before_any_fetch():
    async def run():
        interaction = _preview_interaction()
        with (patch.object(content_game_preferences, 'read', return_value=False),
              patch.object(safe_source_fetch, 'fetch_steam_news', new=AsyncMock()) as fetch):
            await bot.news_preview_cmd.callback(interaction)
        fetch.assert_not_awaited()
        assert 'لم نتصل بالمصدر' in interaction.followup.send.await_args.args[0]
        # اللعبة الافتراضية cs2 نفسها الآن داخل البوابة (نفس مساعد البوابة لكل الألعاب).
        assert 'اللعبة غير مختارة' in interaction.followup.send.await_args.args[0]
    asyncio.run(run())


def test_cs2_news_preview_fetches_after_explicit_selection():
    async def run():
        interaction = _preview_interaction()
        payload = news(gid='6401', title='CS2 update')
        with (patch.object(content_game_preferences, 'read', return_value=True) as read,
              patch.object(safe_source_fetch, 'fetch_steam_news',
                           new=AsyncMock(return_value=payload)) as fetch):
            await bot.news_preview_cmd.callback(interaction)
        assert read.call_args.args[-2:] == (1, 'cs2')
        fetch.assert_awaited_once_with('cs2')
        assert interaction.followup.send.await_args.kwargs['ephemeral'] is True
    asyncio.run(run())


# ══════════════════ L17 (2): settings reply accurately describes the performed action ══════════════════

def test_content_settings_reply_describes_the_actual_action():
    async def run():
        interaction = _preview_interaction()
        interaction.guild.get_channel = lambda _channel_id: None
        with (patch.object(guild_content_settings, 'read', return_value=(555, 1)),
              patch.object(guild_content_settings, 'set_enabled') as set_enabled):
            await bot.content_settings_cmd.callback(interaction, action='disable')
        set_enabled.assert_called_once()
        text = interaction.followup.send.await_args.args[0]
        assert 'تم إيقاف النشر لهذا المصدر' in text
        assert 'المفتاح العام' in text
        # العبارة القديمة المضللة اختفت من رد الإعدادات.
        assert 'No publication performed' not in text
        status_interaction = _preview_interaction()
        with patch.object(guild_content_settings, 'read', return_value=(555, 0)):
            await bot.content_settings_cmd.callback(status_interaction, action='status')
        assert 'عرض الإعداد الحالي دون أي تغيير' in status_interaction.followup.send.await_args.args[0]
    asyncio.run(run())


# ══════════════════ L18: the per-pass cap is checked before scanning channel history ══════════════════

class _CapChannel:
    def __init__(self):
        self.sends = []
        self.send = AsyncMock(side_effect=self._send)

    async def _send(self, **_kwargs):
        message = SimpleNamespace(id=700 + len(self.sends))
        self.sends.append(message)
        return message


class CapBeforeHistoryTests(unittest.TestCase):
    GUILD_ID = 90000411

    def setUp(self):
        self.original_bot = bot.bot
        bot.bot = SimpleNamespace(user=SimpleNamespace(id=70000421))
        for table in ('free_game_posts', 'free_game_sync_state'):
            bot._db.execute(f'DELETE FROM {table} WHERE guild_id=?', (self.GUILD_ID,))
        bot._db.commit()

    def tearDown(self):
        for table in ('free_game_posts', 'free_game_sync_state'):
            bot._db.execute(f'DELETE FROM {table} WHERE guild_id=?', (self.GUILD_ID,))
        bot._db.commit()
        bot.bot = self.original_bot

    def test_cap_skips_the_history_scan_for_offers_beyond_the_limit(self):
        channel = _CapChannel()
        guild = SimpleNamespace(id=self.GUILD_ID)
        feed = [_gamerpower_offer(501), _gamerpower_offer(502)]
        with (patch.object(bot, '_LEGACY_FREE_GAME_PUBLISH_ENABLED', True),
              patch.object(bot.C, 'FREE_GAMES_MAX_POSTS_PER_PASS', 1),
              patch.object(bot, '_find_posted_free_game',
                           new=AsyncMock(return_value=None)) as history_scan):
            first = asyncio.run(bot._process_free_game_offers(guild, channel, feed))
            self.assertEqual(first['posted'], 1)  # 501 فقط؛ 502 يُسجّل baseline
            self.assertEqual(history_scan.await_count, 1)

            feed.append(_gamerpower_offer(503))
            second = asyncio.run(bot._process_free_game_offers(guild, channel, feed))
            self.assertEqual(second['posted'], 1)  # 503 المعلّق الجديد يُفحص ويُنشر
            self.assertEqual(history_scan.await_count, 2)

            # دورة ثالثة بعُرضين معلّقين: الأول يُنشر والثاني يتجاوز الحد
            # → يُتخطى قبل أي مسح لسجل القناة (L18).
            feed.extend((_gamerpower_offer(504), _gamerpower_offer(505)))
            third = asyncio.run(bot._process_free_game_offers(guild, channel, feed))
            self.assertEqual(third['posted'], 1)
            self.assertEqual(history_scan.await_count, 3)  # مسح واحد فقط للعرض 504
            self.assertEqual(len(channel.sends), 3)


# ══════════════════ L29: guild notifications run concurrently under a bounded semaphore ══════════════════
# سقف التزامن (Semaphore 5) مُختبَر في tests/test_member_content_notifications.py
# (test_member_notification_task_runs_guilds_concurrently_with_bounded_semaphore).


def test_publish_cycle_error_contract_keeps_guild_errors_logged(migrated_db):
    """The guarded pass still isolates per-source failures instead of aborting the cycle."""
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        setup_news_destination(migrated_db, guild)
        with (_setup_destination_patch(),
              patch.object(safe_source_fetch, 'fetch_steam_news',
                           new=AsyncMock(return_value=news())),
              patch.object(content_outbox, 'reserve', side_effect=content_outbox.OutboxConflict('synthetic'))):
            await content_publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        channel.send.assert_not_awaited()
        assert content_outbox.get(migrated_db, 1, 'steamnews-apex-legends', '123') is None
    asyncio.run(run())
