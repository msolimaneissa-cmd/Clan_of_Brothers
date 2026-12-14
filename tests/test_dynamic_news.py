"""Dynamic news: isolated SQLite and mocked Discord/Steam only."""
import asyncio
import re
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot
import content_outbox
import content_publisher
import dynamic_news_games as games
import safe_source_fetch
from test_content_publisher import FakeChannel
from test_owner_control import interaction, member


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / 'synthetic.sqlite')
    with sqlite3.connect(path) as conn:
        for file in sorted(Path('migrations').glob('phase*.sql'), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if file.name == 'phase15_streamer_effect_intents.sql':
                continue
            conn.executescript(file.read_text())
        conn.execute('CREATE TABLE trusted_staff_roles(guild_id INTEGER,role_name TEXT,role_id INTEGER)')
        conn.execute('INSERT INTO trusted_staff_roles VALUES(1,?,42)', (bot.C.FOUNDER_ROLE,))
    return path


def feed(app=42):
    return {'appnews': {'appid': app, 'newsitems': [{'appid': app, 'gid': '321', 'title': 'Update',
             'date': int(time.time()) - 1, 'is_external_url': False,
             'url': f'https://store.steampowered.com/news/app/{app}/view/321'}]}}


def test_crud_defaults_disabled_guild_scoped_and_validated(database):
    games.add(database, 1, 42, 'Example', 2)
    assert games.read(database, 1, 42) == ('Example', 2, False)
    assert games.read(database, 2, 42) is None
    with pytest.raises(sqlite3.IntegrityError):
        games.add(database, 1, 42, 'Other', 2)
    with pytest.raises(ValueError):
        games.add(database, 1, True, 'Test', 2)
    with pytest.raises(ValueError):
        games.add(database, 1, 43, 'Bad\u202ename', 2)
    with pytest.raises(ValueError):
        games.set_enabled(database, 1, 42, True, 3)
    games.set_enabled(database, 1, 42, True, 2)
    assert games.read(database, 1, 42) == ('Example', 2, True)
    games.set_enabled(database, 1, 42, False, 2)
    games.delete(database, 1, 42, 2)
    assert games.read(database, 1, 42) is None


@pytest.mark.asyncio
async def test_modal_add_and_actions_recheck_founder(database):
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 2
    channel.name = bot.C.GAM_NEWS
    guild = SimpleNamespace(id=1, text_channels=[channel], get_channel=lambda cid: channel if cid == 2 else None,
                            me=object())
    channel.guild = guild
    channel.permissions_for.return_value = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)
    i = interaction(member(102, [42]), guild)
    components = bot._admin_subsystem.components
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        # إصلاح L23: معرّف اللعبة لازم يكون ضمن خريطة ألعاب الأخبار المعتمدة —
        # استخدمنا 730 (CS2) بدل رقم اعتباطي، مع اختبار رفض المعرفات المجهولة.
        modal = components.ControlNewsGameModal(102, 1)
        modal.game_name.component._value = 'Synthetic game'
        modal.app_id.component._value = '730'
        await modal.on_submit(i)
        assert games.read(database, 1, 730) == ('Synthetic game', 2, False)
        unknown = components.ControlNewsGameModal(102, 1)
        unknown.game_name.component._value = 'Unknown game'
        unknown.app_id.component._value = '42'
        unknown_response = SimpleNamespace(send_message=AsyncMock())
        unknown_i = SimpleNamespace(guild=guild, user=member(102, [42]),
                                    response=unknown_response,
                                    followup=SimpleNamespace(send=AsyncMock()))
        await unknown.on_submit(unknown_i)
        assert 'مش ضمن ألعاب الأخبار المعتمدة' in unknown_response.send_message.await_args.args[0]
        assert games.read(database, 1, 42) is None
        view = components.ControlDynamicGameActions(102, 1, 730)
        await view.apply(i, 'enable')
        assert not games.read(database, 1, 730)[2]
        enable_confirmation = i.followup.send.await_args.kwargs['view']
        await enable_confirmation.confirm.callback(i)
        assert games.read(database, 1, 730)[2]
        i.user.roles = []
        await view.apply(i, 'delete')
        assert games.read(database, 1, 730)[2]
        i.user.roles = [SimpleNamespace(id=42)]
        await view.apply(i, 'disable')
        assert not games.read(database, 1, 730)[2]
        await view.apply(i, 'delete')
        assert games.read(database, 1, 730) is not None
        delete_confirmation = i.followup.send.await_args.kwargs['view']
        await delete_confirmation.confirm.callback(i)
        assert games.read(database, 1, 730) is None


def test_publisher_opt_in_dedup_and_disable_delete(database):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        games.add(database, 1, 42, 'Synthetic game', 2)
        fetch = AsyncMock(return_value=feed())
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(safe_source_fetch, 'fetch_steam_news_app', fetch)):
            await content_publisher.publish_guild(database, guild, 7, enabled=lambda: True)
            fetch.assert_not_awaited()
            games.set_enabled(database, 1, 42, True, 2)
            await content_publisher.publish_guild(database, guild, 7, enabled=lambda: False)
            fetch.assert_not_awaited()
            await content_publisher.publish_guild(database, guild, 7, enabled=lambda: True)
            await content_publisher.publish_guild(database, guild, 7, enabled=lambda: True)
            assert content_outbox.get(database, 1, 'steamapp-42', '321')[1] == 'sent'
            channel.send.assert_awaited_once()
            # M17: المحتوى متطابق في الدورة الثانية؛ يُتحقّق بالجلب دون إعادة تعديل.
            next(iter(channel.messages.values())).edit.assert_not_awaited()
            games.set_enabled(database, 1, 42, False, 2)
            await content_publisher.publish_guild(database, guild, 7, enabled=lambda: True)
            games.delete(database, 1, 42, 2)
            await content_publisher.publish_guild(database, guild, 7, enabled=lambda: True)
            assert fetch.await_count == 2
            assert content_outbox.get(database, 1, 'steamapp-42', '321')[1] == 'sent'
    asyncio.run(run())


def test_dynamic_response_mismatched_id_rejected():
    with pytest.raises(safe_source_fetch.SourceFetchError):
        safe_source_fetch.dynamic_news_candidates(feed(42), app_id=43, name='Game')


def test_dynamic_alias_reservation_refuses_existing_legacy_intent(database):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        games.add(database, 1, 730, 'Counter Strike', 2)
        games.set_enabled(database, 1, 730, True, 2)
        content_outbox.reserve(database, 1, 'steamnews-cs2', '321', 2)
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(safe_source_fetch, 'fetch_steam_news_app', new=AsyncMock(return_value=feed(730)))):
            await content_publisher.publish_guild(database, guild, 7, enabled=lambda: True)
        channel.send.assert_not_awaited()
        assert content_outbox.get(database, 1, 'steamapp-730', '321') is None
    asyncio.run(run())


def test_alias_reservations_are_mutually_exclusive(database):
    from concurrent.futures import ThreadPoolExecutor

    def reserve(source, other):
        try:
            return content_outbox.reserve(database, 1, source, '321', 2, alternate_sources=(other,))
        except content_outbox.OutboxConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(reserve, 'steamapp-730', 'steamnews-cs2')
        b = pool.submit(reserve, 'steamnews-cs2', 'steamapp-730')
        assert sum(x is not None for x in (a.result(), b.result())) == 1


def test_disable_during_fetch_never_sends_or_automatically_releases(database):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        games.add(database, 1, 42, 'Synthetic game', 2)
        games.set_enabled(database, 1, 42, True, 2)

        async def fetch(_):
            games.set_enabled(database, 1, 42, False, 2)
            return feed()

        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(safe_source_fetch, 'fetch_steam_news_app', side_effect=fetch)):
            await content_publisher.publish_guild(database, guild, 7, enabled=lambda: True)
        channel.send.assert_not_awaited()
        assert content_outbox.get(database, 1, 'steamapp-42', '321')[1] == 'reserved'
    asyncio.run(run())


def test_dynamic_limit_rejects_excess_and_keeps_other_guilds_independent(database):
    for app in range(1, 26):
        games.add(database, 1, app, f'Game {app}', 2)
    with pytest.raises(ValueError):
        games.add(database, 1, 26, 'Too many', 2)
    games.add(database, 2, 26, 'Other guild', 3)
    assert len(games.list_games(database, 1)) == 25
    assert len(games.list_games(database, 2)) == 1


@pytest.mark.asyncio
async def test_modal_rejects_invalid_app_and_ambiguous_channel_and_unauthorized(database):
    channel = MagicMock(spec=discord.TextChannel)
    channel.id, channel.name = 2, bot.C.GAM_NEWS
    guild = SimpleNamespace(id=1, text_channels=[channel], get_channel=lambda _: channel, me=object())
    channel.guild = guild
    channel.permissions_for.return_value = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)
    i = interaction(member(102, [42]), guild)
    cls = bot._admin_subsystem.components.ControlNewsGameModal
    with (patch.object(bot.C, 'DB_FILE', database), patch.object(bot.C, 'OWNER_IDS', [])):
        modal = cls(102, 1)
        modal.game_name.component._value = 'Game'
        modal.app_id.component._value = '42&url=x'
        await modal.on_submit(i)
        assert games.list_games(database, 1) == []
        modal.app_id.component._value = '42'
        guild.text_channels.append(channel)
        await modal.on_submit(i)
        assert games.list_games(database, 1) == []
        guild.text_channels.pop()
        i.user.roles = []
        await modal.on_submit(i)
        assert games.list_games(database, 1) == []


def test_dynamic_unknown_send_remains_locked(database):
    async def run():
        guild = SimpleNamespace(id=1, me=object())
        channel = FakeChannel(guild)
        guild.get_channel = lambda cid: channel if cid == 2 else None
        channel.send.side_effect = TimeoutError('uncertain')
        games.add(database, 1, 42, 'Game', 2)
        games.set_enabled(database, 1, 42, True, 2)
        with (patch.object(discord, 'TextChannel', FakeChannel),
              patch.object(safe_source_fetch, 'fetch_steam_news_app', new=AsyncMock(return_value=feed()))):
            await content_publisher.publish_guild(database, guild, 7, enabled=lambda: True)
            await content_publisher.publish_guild(database, guild, 7, enabled=lambda: True)
        channel.send.assert_awaited_once()
        assert content_outbox.get(database, 1, 'steamapp-42', '321')[1] == 'unknown'
    asyncio.run(run())
