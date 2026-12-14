"""Opt-in member Steam notifications; only temporary SQLite and Discord doubles are used."""
import asyncio
import os
import sqlite3
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import re
import pytest

_test_home = tempfile.TemporaryDirectory(prefix="cb-member-content-test-")
os.environ["DB_FILE"] = str(Path(_test_home.name) / "import-only.sqlite")

import bot  # noqa: E402 - set a disposable DB_FILE before importing the bot
import content_publisher  # noqa: E402
import member_content_preferences as preferences  # noqa: E402
import safe_source_fetch  # noqa: E402


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / "member-content.sqlite")
    with sqlite3.connect(path) as conn:
        for migration in sorted(Path("migrations").glob("phase*.sql"), key=lambda p: int(re.match(r'phase(\d+)_', p.name).group(1))):
            if migration.name == "phase15_streamer_effect_intents.sql":
                continue
            conn.executescript(migration.read_text(encoding="utf-8"))
    return path


def news_payload(game_id="apex-legends", gid="987654"):
    app_id = safe_source_fetch._news_app(game_id)
    return {"appnews": {"appid": app_id, "newsitems": [
        {"appid": app_id, "gid": gid, "title": "Synthetic news update", "date": int(time.time()) - 2,
         "is_external_url": False,
         "url": f"https://store.steampowered.com/news/app/{app_id}/view/{gid}"},
    ]}}


class FakeDMChannel:
    def __init__(self, member):
        self.id = 900 + member.id
        self.recipient = SimpleNamespace(id=member.id)


class FakeMember:
    def __init__(self, member_id):
        self.id = member_id
        self.bot = False
        self.dm_channel = FakeDMChannel(self)
        self.messages = []
        self.send = AsyncMock(side_effect=self._send)

    async def _send(self, *, embed, allowed_mentions, **_extra):
        # [سياسة الرسائل F-18] الإنتاج يمرر delete_after — الـ fake يتقبل الكواردز الإضافية.
        message = SimpleNamespace(
            id=1000 + len(self.messages), channel=self.dm_channel, guild=None,
            author=SimpleNamespace(id=7), embeds=[embed])
        self.messages.append(message)
        return message


def test_opt_in_is_scoped_and_repeated_subscribe_does_not_reset_freshness(database):
    assert preferences.subscribe(database, 1, 3, "apex-legends", now=1000)
    assert not preferences.subscribe(database, 1, 3, "apex-legends", now=2000)
    assert preferences.subscribe(database, 2, 3, "apex-legends", now=2000)
    assert preferences.subscribe(database, 1, 4, "apex-legends", now=2000)
    assert preferences.list_games(database, 1, 3) == ["apex-legends"]
    assert preferences.list_active_games(database, 1) == ["apex-legends"]
    assert not preferences.is_subscribed(database, 2, 4, "apex-legends")

    before = preferences.claim_notification(
        database, 1, 3, "apex-legends", "steamnews-apex-legends", "123", published_at=999, now=2001)
    assert before is None
    current = preferences.claim_notification(
        database, 1, 3, "apex-legends", "steamnews-apex-legends", "123", published_at=2500, now=2001)
    assert current is not None


def test_claim_is_concurrent_at_most_once_and_unknown_receipts_are_not_retried(database):
    preferences.subscribe(database, 1, 3, "cs2", now=1000)

    def claim(_):
        return preferences.claim_notification(
            database, 1, 3, "cs2", "steamnews-cs2", "777", published_at=2000, now=2001)

    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(claim, range(4)))
    nonces = [nonce for nonce in claims if nonce is not None]
    assert len(nonces) == 1
    nonce = nonces[0]
    preferences.mark_unknown(
        database, 1, 3, "cs2", "steamnews-cs2", "777", nonce, now=2002)
    assert preferences.claim_notification(
        database, 1, 3, "cs2", "steamnews-cs2", "777", published_at=2000, now=3000) is None
    with sqlite3.connect(database) as conn:
        assert conn.execute(
            "SELECT state,message_id FROM member_content_notification_receipts").fetchone() == ("unknown", None)


def test_user_rate_limit_is_global_and_unstarted_claim_can_be_released(database):
    preferences.subscribe(database, 1, 3, "apex-legends", now=1000)
    preferences.subscribe(database, 2, 3, "gta-v", now=1000)
    nonce = preferences.claim_notification(
        database, 1, 3, "apex-legends", "steamnews-apex-legends", "111", published_at=2000, now=2001)
    assert nonce
    assert preferences.claim_notification(
        database, 2, 3, "gta-v", "steamnews-gta-v", "222", published_at=2000, now=2002) is None
    assert preferences.release_unstarted(
        database, 1, 3, "apex-legends", "steamnews-apex-legends", "111", nonce)
    assert preferences.claim_notification(
        database, 1, 3, "apex-legends", "steamnews-apex-legends", "111", published_at=2000, now=2003)


def test_guild_hourly_dm_cap_blocks_a_forty_first_claim(database):
    # إصلاح M16: ميزانية الساعة تعُدّ الإيصالات المُسلّمة فقط (sent)؛
    # لذا يُسلّم الاختبار أول 40 مطالبة (mark_sent) قبل أن يُرفض الرقم 41.
    for user_id in range(1, preferences.MAX_PER_GUILD_PER_HOUR + 2):
        preferences.subscribe(database, 1, user_id, "cs2", now=1000)
        claim = preferences.claim_notification(
            database, 1, user_id, "cs2", "steamnews-cs2", str(10000 + user_id),
            published_at=2000, now=2001)
        if user_id <= preferences.MAX_PER_GUILD_PER_HOUR and claim:
            preferences.mark_sent(
                database, 1, user_id, "cs2", "steamnews-cs2", str(10000 + user_id),
                claim, 9999000 + user_id, now=2001)
        assert bool(claim) is (user_id <= preferences.MAX_PER_GUILD_PER_HOUR)
    assert preferences.list_recipients(
        database, 1, "cs2", "steamnews-cs2", str(10000 + preferences.MAX_PER_GUILD_PER_HOUR + 1),
        published_at=2000, now=2002) == []


def test_offer_claim_requires_exact_mapped_steam_app_id(database):
    preferences.subscribe(database, 1, 3, "gta-v", now=1000)
    with pytest.raises(ValueError):
        preferences.claim_notification(
            database, 1, 3, "gta-v", "steam-free", "730", now=2000)
    nonce = preferences.claim_notification(
        database, 1, 3, "gta-v", "steam-free", "271590", now=2000)
    assert nonce
    preferences.mark_sent(
        database, 1, 3, "gta-v", "steam-free", "271590", nonce, 999, now=2001)
    assert preferences.claim_notification(
        database, 1, 3, "gta-v", "steam-free", "271590", now=3000) is None


def test_unsubscribe_and_member_departure_remove_preferences_and_receipts(database):
    preferences.subscribe(database, 1, 3, "cs2", now=1000)
    preferences.subscribe(database, 1, 3, "gta-v", now=1000)
    nonce = preferences.claim_notification(
        database, 1, 3, "cs2", "steamnews-cs2", "555", published_at=2000, now=2001)
    assert nonce
    assert preferences.unsubscribe(database, 1, 3, "cs2")
    assert preferences.list_games(database, 1, 3) == ["gta-v"]
    assert preferences.remove_member(database, 1, 3) == 2
    assert preferences.list_games(database, 1, 3) == []


def test_news_dms_only_go_to_members_with_explicit_fresh_subscription(database):
    async def run():
        date = int(time.time()) - 10
        payload = news_payload(gid="987654")
        payload["appnews"]["newsitems"][0]["date"] = date
        opted_in, not_subscribed, too_late = FakeMember(3), FakeMember(4), FakeMember(5)
        preferences.subscribe(database, 1, opted_in.id, "apex-legends", now=date - 5)
        preferences.subscribe(database, 1, too_late.id, "apex-legends", now=date + 1)
        members = {member.id: member for member in (opted_in, not_subscribed, too_late)}
        guild = SimpleNamespace(id=1, unavailable=False, get_member=members.get)
        with (patch.object(safe_source_fetch, "fetch_steam_news", new=AsyncMock(return_value=payload)),
              patch.object(safe_source_fetch, "fetch_steam_free_search",
                           new=AsyncMock(return_value={"success": 1, "results_html": ""})),
              patch.object(safe_source_fetch, "fetch_steam_store_app", new=AsyncMock()) as detail):
            result = await content_publisher.notify_guild_members(
                database, guild, 7, enabled=lambda: True)
            assert result == {"attempted": 1, "sent": 1}
            second = await content_publisher.notify_guild_members(
                database, guild, 7, enabled=lambda: True)
        assert second == {"attempted": 0, "sent": 0}
        opted_in.send.assert_awaited_once()
        not_subscribed.send.assert_not_awaited()
        too_late.send.assert_not_awaited()
        detail.assert_not_awaited()
        sent = opted_in.send.await_args
        assert sent.kwargs["allowed_mentions"].to_dict()["parse"] == []
        assert sent.kwargs["embed"].url == payload["appnews"]["newsitems"][0]["url"]
        assert "content_interest" in sent.kwargs["embed"].footer.text

    asyncio.run(run())


def test_exact_id_steam_offer_can_notify_but_unmapped_titles_are_ignored(database):
    async def run():
        member = FakeMember(3)
        preferences.subscribe(database, 1, member.id, "gta-v", now=time.time() - 1)
        guild = SimpleNamespace(id=1, unavailable=False, get_member=lambda uid: member if uid == 3 else None)
        details = {"271590": {"success": True, "data": {
            "type": "game", "is_free": False, "name": "Grand Theft Auto V",
            "steam_appid": 271590, "short_description": "Synthetic game details.",
            "price_overview": {"initial": 1000, "final": 0, "discount_percent": 100},
        }}}
        search = {"success": 1,
                  "results_html": '<a data-ds-appid="271590"></a><a data-ds-appid="1172470"></a>'}
        news = AsyncMock(return_value={"appnews": {"appid": 271590, "newsitems": []}})
        store_details = AsyncMock(side_effect=lambda app_id: details if app_id == 271590 else {})
        with (patch.object(safe_source_fetch, "fetch_steam_news", news),
              patch.object(safe_source_fetch, "fetch_steam_free_search", new=AsyncMock(return_value=search)),
              patch.object(safe_source_fetch, "fetch_steam_store_app", store_details)):
            result = await content_publisher.notify_guild_members(
                database, guild, 7, enabled=lambda: True)
        assert result == {"attempted": 1, "sent": 1}
        store_details.assert_awaited_once_with(271590)
        member.send.assert_awaited_once()
        embed = member.send.await_args.kwargs["embed"]
        assert embed.url == "https://store.steampowered.com/app/271590/"
        assert "لا يثبت" in embed.description

    asyncio.run(run())


def test_disabled_notifications_do_not_query_schema_or_fetch_sources(database):
    async def run():
        guild = SimpleNamespace(id=1, get_member=lambda _uid: None)
        with (patch.object(preferences, "list_active_games") as list_games,
              patch.object(safe_source_fetch, "fetch_steam_news", new=AsyncMock()) as fetch):
            result = await content_publisher.notify_guild_members(
                database, guild, 7, enabled=lambda: False)
        assert result == {"attempted": 0, "sent": 0}
        list_games.assert_not_called()
        fetch.assert_not_awaited()

    asyncio.run(run())


def test_timeout_receipt_blocks_automatic_dm_retry(database):
    async def run():
        member = FakeMember(3)
        member.send.side_effect = TimeoutError("synthetic ambiguous delivery")
        date = int(time.time()) - 5
        payload = news_payload(gid="123456")
        payload["appnews"]["newsitems"][0]["date"] = date
        preferences.subscribe(database, 1, member.id, "apex-legends", now=date - 1)
        guild = SimpleNamespace(id=1, unavailable=False, get_member=lambda uid: member if uid == 3 else None)
        with (patch.object(safe_source_fetch, "fetch_steam_news", new=AsyncMock(return_value=payload)),
              patch.object(safe_source_fetch, "fetch_steam_free_search",
                           new=AsyncMock(return_value={"success": 1, "results_html": ""}))):
            first = await content_publisher.notify_guild_members(database, guild, 7, enabled=lambda: True)
            second = await content_publisher.notify_guild_members(database, guild, 7, enabled=lambda: True)
        assert first == {"attempted": 1, "sent": 0}
        assert second == {"attempted": 0, "sent": 0}
        member.send.assert_awaited_once()
        with sqlite3.connect(database) as conn:
            assert conn.execute(
                "SELECT state FROM member_content_notification_receipts").fetchone() == ("unknown",)

    asyncio.run(run())


def test_member_content_command_is_private_self_opt_in_and_off_by_default(database):
    async def run():
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=1), user=SimpleNamespace(id=3, bot=False),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))
        with (patch.object(bot.C, "DB_FILE", database),
              patch.object(bot.C, "MEMBER_CONTENT_NOTIFICATIONS_ENABLED", False)):
            await bot.content_interest_cmd.callback(interaction, action="subscribe", game="apex-legends")
            await bot.content_interest_cmd.callback(interaction, action="status")
        assert preferences.list_games(database, 1, 3) == ["apex-legends"]
        assert interaction.followup.send.await_count == 2
        assert "متوقفة حاليًا" in interaction.followup.send.await_args.args[0]
        assert interaction.followup.send.await_args.kwargs["ephemeral"] is True
        assert not interaction.followup.send.await_args.kwargs["allowed_mentions"].everyone

    asyncio.run(run())


def test_member_command_rejects_bots_and_unknown_games_without_writing(database):
    async def run():
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=1), user=SimpleNamespace(id=3, bot=True),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))
        with patch.object(bot.C, "DB_FILE", database):
            await bot.content_interest_cmd.callback(interaction, action="subscribe", game="apex-legends")
        assert interaction.response.send_message.await_count == 1
        assert interaction.response.defer.await_count == 0
        assert preferences.list_games(database, 1, 3) == []

    asyncio.run(run())


def test_member_notification_environment_flag_defaults_off_and_requires_exact_one():
    import subprocess
    import sys

    env = {key: value for key, value in os.environ.items()
           if key != "MEMBER_CONTENT_NOTIFICATIONS_ENABLED"}
    for value, expected in ((None, "False"), ("true", "False"), ("0", "False"), ("1", "True")):
        if value is None:
            env.pop("MEMBER_CONTENT_NOTIFICATIONS_ENABLED", None)
        else:
            env["MEMBER_CONTENT_NOTIFICATIONS_ENABLED"] = value
        result = subprocess.run(
            [sys.executable, "-c", "import config; print(config.MEMBER_CONTENT_NOTIFICATIONS_ENABLED)"],
            env=env, text=True, capture_output=True, check=True)
        assert result.stdout.strip() == expected


def test_member_departure_listener_erases_private_preference_history(database):
    async def run():
        member = SimpleNamespace(id=3, bot=False, guild=SimpleNamespace(id=1))
        preferences.subscribe(database, 1, 3, "cs2", now=1000)
        with patch.object(bot.C, "DB_FILE", database):
            await bot._content_subsystem.on_member_remove(member)
        assert preferences.list_games(database, 1, 3) == []

    asyncio.run(run())


def test_member_notification_task_has_its_own_global_gate(database):
    async def run():
        guild = SimpleNamespace(id=1)
        fake_bot = SimpleNamespace(guilds=[guild], user=SimpleNamespace(id=7))
        task = bot._content_subsystem.components.member_content_notifications_task
        with (patch.object(bot, "bot", fake_bot), patch.object(bot.C, "DB_FILE", database),
              patch.object(content_publisher, "notify_guild_members", new=AsyncMock()) as notify):
            with patch.object(bot.C, "MEMBER_CONTENT_NOTIFICATIONS_ENABLED", False):
                await task.coro()
                notify.assert_not_awaited()
            with patch.object(bot.C, "MEMBER_CONTENT_NOTIFICATIONS_ENABLED", True):
                await task.coro()
                notify.assert_awaited_once()
                assert notify.await_args.args == (database, guild, 7)
    asyncio.run(run())


def test_member_notification_task_bounds_and_rotates_guilds(database):
    async def run():
        guilds = [SimpleNamespace(id=77), SimpleNamespace(id=78), SimpleNamespace(id=79)]
        fake_bot = SimpleNamespace(guilds=guilds, user=SimpleNamespace(id=7))
        task = bot._content_subsystem.components.member_content_notifications_task
        notify = AsyncMock(side_effect=lambda *_args, **_kwargs: {"attempted": 1, "sent": 1})
        # L29: الميزانية العامة تُوزّع قبل الإطلاق المتزامن؛ حد السيرفرات لكل دورة
        # والحد العام يبقيان محترمين، والدوران يبدأ بعد آخر سيرفر مُخطَّط.
        with (patch.object(bot, "bot", fake_bot), patch.object(bot.C, "DB_FILE", database),
              patch.object(bot.C, "MEMBER_CONTENT_NOTIFICATIONS_ENABLED", True),
              patch.object(content_publisher, "MAX_MEMBER_DMS_GLOBAL_PER_PASS", 25),
              patch.object(content_publisher, "MAX_MEMBER_DMS_PER_GUILD_PASS", 10),
              patch.object(content_publisher, "MAX_MEMBER_GUILDS_PER_PASS", 2),
              patch.object(content_publisher, "notify_guild_members", notify)):
            await task.coro()
            await task.coro()
        order = [call.args[1].id for call in notify.await_args_list]
        assert order == [77, 78, 79, 77]
        assert [call.kwargs["max_notifications"] for call in notify.await_args_list] == [10, 10, 10, 10]
        # بلا قصّ نافذة السيرفرات: كل السيرفرات تُخطَّط كل دورة بالميزانية الكافية.
        notify.reset_mock()
        with (patch.object(bot, "bot", fake_bot), patch.object(bot.C, "DB_FILE", database),
              patch.object(bot.C, "MEMBER_CONTENT_NOTIFICATIONS_ENABLED", True),
              patch.object(content_publisher, "MAX_MEMBER_DMS_GLOBAL_PER_PASS", 25),
              patch.object(content_publisher, "MAX_MEMBER_DMS_PER_GUILD_PASS", 10),
              patch.object(content_publisher, "MAX_MEMBER_GUILDS_PER_PASS", 50),
              patch.object(content_publisher, "notify_guild_members", notify)):
            await task.coro()
        order = [call.args[1].id for call in notify.await_args_list]
        assert order == [78, 79, 77]
        assert [call.kwargs["max_notifications"] for call in notify.await_args_list] == [10, 10, 5]
    asyncio.run(run())


def test_member_notification_task_runs_guilds_concurrently_with_bounded_semaphore(database):
    async def run():
        guilds = [SimpleNamespace(id=81 + index) for index in range(6)]
        fake_bot = SimpleNamespace(guilds=guilds, user=SimpleNamespace(id=7))
        task = bot._content_subsystem.components.member_content_notifications_task
        inside = {"current": 0, "peak": 0}

        async def notify(*_args, **_kwargs):
            # يثبت سقف التزامن: لا يدخل أكثر من 5 سيرفرات في نفس اللحظة.
            inside["current"] += 1
            inside["peak"] = max(inside["peak"], inside["current"])
            await asyncio.sleep(0.01)
            inside["current"] -= 1
            return {"attempted": 1, "sent": 1}

        with (patch.object(bot, "bot", fake_bot), patch.object(bot.C, "DB_FILE", database),
              patch.object(bot.C, "MEMBER_CONTENT_NOTIFICATIONS_ENABLED", True),
              patch.object(content_publisher, "MAX_MEMBER_DMS_GLOBAL_PER_PASS", 120),
              patch.object(content_publisher, "notify_guild_members", side_effect=notify)):
            await task.coro()
        assert inside["peak"] == 5
    asyncio.run(run())
