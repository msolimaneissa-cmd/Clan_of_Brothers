"""Durable publication state with migrated synthetic SQLite and Discord doubles."""
import asyncio
import re
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import pytest

import content_game_preferences as preferences
import content_outbox as outbox
import content_publisher as publisher
import guild_content_settings as settings
import safe_source_fetch as source
import epic_offers
from epic_fixture import offer as epic_offer, payload as epic_payload


@pytest.fixture
def migrated_db(tmp_path):
    path = tmp_path / 'synthetic.sqlite'
    migrations = sorted(Path('migrations').glob('phase*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1)))
    assert {p.name.split('_')[0] for p in migrations} >= {f'phase{i}' for i in range(1, 9)}
    with sqlite3.connect(path) as db:
        for migration in migrations:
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
        message = SimpleNamespace(id=mid, channel=self, guild=self.guild, author=SimpleNamespace(id=7),
                                  embeds=[embed], edit=AsyncMock())
        self.messages[mid] = message
        return message

    def permissions_for(self, _):
        return SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)


def setup_destination(path, guild, game='apex-legends'):
    settings.configure_disabled(path, guild.id, f'steamnews-{game}', 2)
    settings.set_enabled(path, guild.id, f'steamnews-{game}', 2, True)
    preferences.configure(path, guild.id, game, True)


def news(game='apex-legends', app=1172470, gid='123'):
    return {'appnews': {'appid': app, 'newsitems': [
        {'appid': app, 'gid': gid, 'title': 'Synthetic update', 'date': int(time.time()) - 1,
         'is_external_url': False, 'url': f'https://store.steampowered.com/news/app/{app}/view/{gid}'}]}}


def gamerpower_offer(external_id='offer-123'):
    return {'source': 'gamerpower', 'external_id': external_id, 'title': 'Synthetic game',
            'kind': 'game_giveaway', 'status': 'active', 'ends_at': '2099-01-02T00:00:00Z',
            'source_url': f'https://www.gamerpower.com/giveaway/{external_id}',
            'store_url': 'https://store.steampowered.com/app/123/'}


def test_news_publish_then_update_one_marked_message(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        setup_destination(migrated_db, guild)
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(source, 'fetch_steam_news', new=AsyncMock(return_value=news())) as fetch,
              patch.object(source, 'fetch_gamerpower', new=AsyncMock()) as offers):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
            assert outbox.get(migrated_db, 1, 'steamnews-apex-legends', '123')[1] == 'sent'
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        assert fetch.await_count == 2
        offers.assert_not_awaited()
        channel.send.assert_awaited_once()
        message = next(iter(channel.messages.values()))
        # M17: الرسالة المُرسلة مطابقة تمامًا للمحتوى المطلوب؛ يُتحقّق بالجلب دون إعادة تعديل.
        message.edit.assert_not_awaited()
        assert channel.send.await_args.kwargs['allowed_mentions'].to_dict()['parse'] == []
        assert message.embeds[0].footer.text.startswith('CB-CONTENT-V1|')
    asyncio.run(run())


def test_uncertain_send_never_retries_and_disabled_never_fetches(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        setup_destination(migrated_db, guild)
        channel.send.side_effect = TimeoutError('synthetic')
        fetch = AsyncMock(return_value=news())
        with patch.object(discord, 'TextChannel', FakeChannel), patch.object(source, 'fetch_steam_news', fetch):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: False)
            fetch.assert_not_awaited()
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
            assert outbox.get(migrated_db, 1, 'steamnews-apex-legends', '123')[1] == 'unknown'
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        channel.send.assert_awaited_once()
    asyncio.run(run())


def test_missing_or_foreign_message_never_causes_replacement(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        setup_destination(migrated_db, guild)
        nonce = outbox.reserve(migrated_db, 1, 'steamnews-apex-legends', '123', 2)
        outbox.mark_sent(migrated_db, 1, 'steamnews-apex-legends', '123', nonce, 2, 10)
        channel.fetch_message.side_effect = OSError('not accessible')
        with patch.object(discord, 'TextChannel', FakeChannel), patch.object(source, 'fetch_steam_news', new=AsyncMock(return_value=news())):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        channel.send.assert_not_awaited()
    asyncio.run(run())


def test_gamerpower_offer_posts_and_updates_with_marker(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        settings.configure_disabled(migrated_db, 1, 'gamerpower', 2)
        settings.set_enabled(migrated_db, 1, 'gamerpower', 2, True)
        row = gamerpower_offer()
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(source, 'fetch_gamerpower', new=AsyncMock(return_value=[row])) as fetch,
              patch.object(source, 'gamerpower_candidates', new=AsyncMock(return_value=[row])) as candidates):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        assert fetch.await_count == 2
        assert candidates.await_count == 2
        channel.send.assert_awaited_once()
        message = next(iter(channel.messages.values()))
        # M17: المحتوى المطلوب مطابق للرسالة الحالية؛ لا إعادة تعديل في كل دورة.
        message.edit.assert_not_awaited()
        assert outbox.get(migrated_db, 1, 'gamerpower', 'offer-123')[1] == 'sent'
        assert 'Availability is not independently verified' in message.embeds[0].description
        assert message.embeds[0].url == row['store_url']
    asyncio.run(run())


def test_gamerpower_uncertain_send_is_never_retried(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        settings.configure_disabled(migrated_db, 1, 'gamerpower', 2)
        settings.set_enabled(migrated_db, 1, 'gamerpower', 2, True)
        row = gamerpower_offer()
        channel.send.side_effect = TimeoutError('synthetic')
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(source, 'fetch_gamerpower', new=AsyncMock(return_value=[row])),
              patch.object(source, 'gamerpower_candidates', new=AsyncMock(return_value=[row]))):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        channel.send.assert_awaited_once()
        assert outbox.get(migrated_db, 1, 'gamerpower', 'offer-123')[1] == 'unknown'
    asyncio.run(run())


def test_epic_valid_offer_posts_and_updates_with_marker(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        settings.configure_disabled(migrated_db, 1, 'epic-free', 2)
        settings.set_enabled(migrated_db, 1, 'epic-free', 2, True)
        row = epic_offer()
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(source, 'fetch_epic_promotions', new=AsyncMock(return_value=epic_payload(row)))):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        channel.send.assert_awaited_once()
        message = next(iter(channel.messages.values()))
        # M17: لا تعديل مكرر لمحتوى متطابق؛ الإيمبد المُرسل يحمل الماركر والصلاحيات الصحيحة.
        message.edit.assert_not_awaited()
        assert channel.send.await_args.kwargs['allowed_mentions'].to_dict()['parse'] == []
        assert outbox.get(migrated_db, 1, 'epic-free', epic_offers.parse_offer(row)['external_id'])[1] == 'sent'
        assert 'Free Epic Games offer' in message.embeds[0].description
    asyncio.run(run())


def test_epic_uncertain_send_is_never_retried(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        settings.configure_disabled(migrated_db, 1, 'epic-free', 2)
        settings.set_enabled(migrated_db, 1, 'epic-free', 2, True)
        row = epic_offer()
        channel.send.side_effect = TimeoutError('unknown')
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(source, 'fetch_epic_promotions', new=AsyncMock(return_value=epic_payload(row)))):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        channel.send.assert_awaited_once()
        assert outbox.get(migrated_db, 1, 'epic-free', epic_offers.parse_offer(row)['external_id'])[1] == 'unknown'
    asyncio.run(run())


def test_concurrent_attempts_reserve_only_once(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        setup_destination(migrated_db, guild)
        raw = {**news()['appnews']['newsitems'][0], 'game_id': 'apex-legends'}
        with patch.object(discord, 'TextChannel', FakeChannel):
            await asyncio.gather(*(publisher._publish_item(migrated_db, guild, channel, raw, 'news', 7,
                                                           enabled=lambda: True) for _ in range(2)),
                                 return_exceptions=True)
        channel.send.assert_awaited_once()
        assert outbox.get(migrated_db, 1, 'steamnews-apex-legends', '123')[1] == 'sent'
    asyncio.run(run())


def test_record_failure_stays_reserved_without_retry(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        setup_destination(migrated_db, guild)
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(source, 'fetch_steam_news', new=AsyncMock(return_value=news())),
              patch.object(outbox, 'mark_sent', side_effect=sqlite3.OperationalError('synthetic'))):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        assert outbox.get(migrated_db, 1, 'steamnews-apex-legends', '123')[1] == 'reserved'
        channel.send.assert_awaited_once()
    asyncio.run(run())


def test_preferences_and_disabled_destination_prevent_fetch(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        setup_destination(migrated_db, guild)
        settings.set_enabled(migrated_db, 1, 'steamnews-apex-legends', 2, False)
        fetch = AsyncMock(return_value=news())
        with patch.object(discord, 'TextChannel', FakeChannel), patch.object(source, 'fetch_steam_news', fetch):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
            settings.set_enabled(migrated_db, 1, 'steamnews-apex-legends', 2, True)
            preferences.configure(migrated_db, 1, 'apex-legends', False)
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        fetch.assert_not_awaited()
        channel.send.assert_not_awaited()
    asyncio.run(run())


def test_two_selected_games_publish_independently(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        for game in ('apex-legends', 'cs2'):
            setup_destination(migrated_db, guild, game)
        # M17: الدورة الثانية تعيد جلب نفس حِمل الأخبار (تاريخ الخبر ثابت) —
        # news() تعتمد على int(time.time()) ولو استُدعيت من جديد بين الدورتين
        # لتغيّر <t:date:R> في الإيمبد وعبر حدّ الثانية تُنتج تعديلًا زائفًا.
        # نفس دلالات fetch الأصلية لأي معرّف لعبة + تخزين مؤقت للحمولات المعروفة.
        payloads = {game: news(game, 730 if game == 'cs2' else 1172470)
                    for game in ('apex-legends', 'cs2')}
        def cached_fetch(game):
            return payloads.get(game) or news(game, 730 if game == 'cs2' else 1172470)
        with patch.object(discord, 'TextChannel', FakeChannel), patch.object(source, 'fetch_steam_news', side_effect=cached_fetch):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        assert channel.send.await_count == 2
        # M17: كل رسالة مطابقة لمحتواها المطلوب؛ لا إعادة تعديل في الدورة الثانية.
        assert all(message.edit.await_count == 0 for message in channel.messages.values())
        assert outbox.get(migrated_db, 1, 'steamnews-cs2', '123')[1] == 'sent'
        assert outbox.get(migrated_db, 1, 'steamnews-apex-legends', '123')[1] == 'sent'
    asyncio.run(run())


def test_guarded_task_respects_global_flag_and_calls_wired_publisher(migrated_db):
    import bot

    async def run():
        guild = SimpleNamespace(id=1)
        fake_bot = SimpleNamespace(guilds=[guild], user=SimpleNamespace(id=7))
        task = bot._content_subsystem.components.guarded_content_task
        with (patch.object(bot, 'bot', fake_bot), patch.object(bot.C, 'DB_FILE', migrated_db),
              patch.object(publisher, 'publish_guild', new=AsyncMock()) as publish):
            with patch.object(bot.C, 'CONTENT_AUTOPUBLISH_ENABLED', False):
                await task.coro()
                publish.assert_not_awaited()
            with patch.object(bot.C, 'CONTENT_AUTOPUBLISH_ENABLED', True):
                await task.coro()
                publish.assert_awaited_once()
                assert publish.await_args.args == (migrated_db, guild, 7)
    asyncio.run(run())


def test_enabling_destination_is_conditional_and_reconfiguration_disables(migrated_db):
    settings.configure_disabled(migrated_db, 1, 'gamerpower', 2)
    with pytest.raises(ValueError):
        settings.set_enabled(migrated_db, 1, 'gamerpower', 3, True)
    assert settings.read(migrated_db, 1, 'gamerpower') == (2, 0)
    settings.set_enabled(migrated_db, 1, 'gamerpower', 2, True)
    assert settings.read(migrated_db, 1, 'gamerpower') == (2, 1)
    settings.configure_disabled(migrated_db, 1, 'gamerpower', 3)
    assert settings.read(migrated_db, 1, 'gamerpower') == (3, 0)


def test_content_setting_staff_check_and_explicit_enable_disable(migrated_db):
    import bot

    class Member:
        pass

    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        interaction = SimpleNamespace(guild=guild, user=Member(),
                                      response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        settings.configure_disabled(migrated_db, 1, 'epic-free', 2)
        command = bot.content_settings_cmd
        with (patch.object(discord, 'Member', Member), patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(bot.C, 'DB_FILE', migrated_db)):
            with patch.object(bot, 'staff_level', return_value=1):
                assert not await command.checks[0](interaction)
                assert settings.read(migrated_db, 1, 'epic-free') == (2, 0)
            with patch.object(bot, 'staff_level', return_value=4):
                assert await command.checks[0](interaction)
                await command.callback(interaction, action='enable')
                assert settings.read(migrated_db, 1, 'epic-free') == (2, 1)
                guild.get_channel = lambda _: None
                await command.callback(interaction, action='disable')
                assert settings.read(migrated_db, 1, 'epic-free') == (2, 0)
        assert interaction.followup.send.await_args.kwargs['ephemeral'] is True
    asyncio.run(run())


def test_opt_in_flag_is_off_without_exact_value():
    import os
    import subprocess
    import sys

    env = {key: value for key, value in os.environ.items() if key != 'CONTENT_AUTOPUBLISH_ENABLED'}
    for value, expected in ((None, 'False'), ('true', 'False'), ('0', 'False'), ('1', 'True')):
        if value is None:
            env.pop('CONTENT_AUTOPUBLISH_ENABLED', None)
        else:
            env['CONTENT_AUTOPUBLISH_ENABLED'] = value
        result = subprocess.run([sys.executable, '-c', 'import config; print(config.CONTENT_AUTOPUBLISH_ENABLED)'],
                                env=env, text=True, capture_output=True, check=True)
        assert result.stdout.strip() == expected


def test_cancellation_after_dispatch_stays_locked(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        setup_destination(migrated_db, guild)
        entered = asyncio.Event()
        async def send(**_kwargs):
            entered.set()
            await asyncio.Event().wait()
        channel.send.side_effect = send
        raw = {**news()['appnews']['newsitems'][0], 'game_id': 'apex-legends'}
        with patch.object(discord, 'TextChannel', FakeChannel):
            task = asyncio.create_task(publisher._publish_item(migrated_db, guild, channel, raw, 'news', 7,
                                                               enabled=lambda: True))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert outbox.get(migrated_db, 1, 'steamnews-apex-legends', '123')[1] == 'reserved'
            assert await publisher._publish_item(migrated_db, guild, channel, raw, 'news', 7,
                                                 enabled=lambda: True) == 'unresolved'
        channel.send.assert_awaited_once()
    asyncio.run(run())


def test_foreign_author_never_edits_or_reposts(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        setup_destination(migrated_db, guild)
        nonce = outbox.reserve(migrated_db, 1, 'steamnews-apex-legends', '123', 2)
        outbox.mark_sent(migrated_db, 1, 'steamnews-apex-legends', '123', nonce, 2, 10)
        embed = discord.Embed(title='Other')
        import content_sync
        embed.set_footer(text=content_sync.marker('steamnews-apex-legends', '123', nonce))
        msg = SimpleNamespace(id=10, channel=channel, guild=guild, author=SimpleNamespace(id=8),
                              embeds=[embed], edit=AsyncMock())
        channel.messages[10] = msg
        with patch.object(discord, 'TextChannel', FakeChannel), patch.object(source, 'fetch_steam_news', new=AsyncMock(return_value=news())):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        msg.edit.assert_not_awaited()
        channel.send.assert_not_awaited()
    asyncio.run(run())


def test_missing_schema_blocks_fetch_or_send(tmp_path):
    async def run():
        path = str(tmp_path / 'empty.sqlite')
        with sqlite3.connect(path):
            pass
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda _: channel
        with (patch.object(source, 'fetch_steam_news', new=AsyncMock()) as fetch,
              pytest.raises(sqlite3.Error)):
            await publisher.publish_guild(path, guild, 7, enabled=lambda: True)
        fetch.assert_not_awaited()
        channel.send.assert_not_awaited()
    asyncio.run(run())


def test_epic_is_not_enabled_by_gamerpower(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        settings.configure_disabled(migrated_db, 1, 'gamerpower', 2)
        settings.set_enabled(migrated_db, 1, 'gamerpower', 2, True)
        fetch = AsyncMock(return_value=epic_payload(epic_offer()))
        gamerpower_fetch = AsyncMock(return_value=[])
        gamerpower_candidates = AsyncMock(return_value=[])
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(source, 'fetch_epic_promotions', fetch),
              patch.object(source, 'fetch_gamerpower', gamerpower_fetch),
              patch.object(source, 'gamerpower_candidates', gamerpower_candidates)):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
            fetch.assert_not_awaited()
            gamerpower_fetch.assert_awaited_once_with()
            gamerpower_candidates.assert_awaited_once_with([])
            channel.send.assert_not_awaited()
            assert settings.read(migrated_db, 1, 'epic-free') == (None, 0)
    asyncio.run(run())


def test_epic_rejects_inactive_and_free_to_play_without_reservation(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        settings.configure_disabled(migrated_db, 1, 'epic-free', 2)
        settings.set_enabled(migrated_db, 1, 'epic-free', 2, True)
        inactive, free_to_play = epic_offer(), epic_offer()
        inactive['promotions']['promotionalOffers'][0]['promotionalOffers'][0]['endDate'] = '2021-01-01T00:00:00Z'
        free_to_play['price']['totalPrice']['originalPrice'] = 0
        fetch = AsyncMock(return_value=epic_payload(inactive, free_to_play))
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(source, 'fetch_epic_promotions', fetch),
              patch.object(outbox, 'reserve') as reserve):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: False)
            fetch.assert_not_awaited()
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        channel.send.assert_not_awaited()
        reserve.assert_not_called()
    asyncio.run(run())


def test_gta_news_requires_separate_opt_in_and_deduplicates(migrated_db):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        setup_destination(migrated_db, guild, 'gta-v')
        fetch = AsyncMock(return_value=news('gta-v', 271590))
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(source, 'fetch_steam_news', fetch)):
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
            await publisher.publish_guild(migrated_db, guild, 7, enabled=lambda: True)
        assert outbox.get(migrated_db, 1, 'steamnews-gta-v', '123')[1] == 'sent'
        channel.send.assert_awaited_once()
        # M17: المحتوى متطابق في الدورة الثانية؛ لا إعادة تعديل.
        next(iter(channel.messages.values())).edit.assert_not_awaited()
        assert fetch.await_count == 2
    asyncio.run(run())
