"""Isolated transaction/Discord-boundary tests for streamer hub effects."""
import asyncio
import importlib
import os
import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

_TEST_DB_DIR = tempfile.TemporaryDirectory(prefix="cb-streamer-effects-import-")
os.environ["DB_FILE"] = os.path.join(_TEST_DB_DIR.name, "bot-import.sqlite")
bot = importlib.import_module("bot")

from db import schema, streamer_hub_sync as effects  # noqa: E402


@pytest.fixture
def database(tmp_path):
    path = str(tmp_path / "streamer-effects.sqlite")
    with sqlite3.connect(path) as conn:
        schema.initialize_schema(conn, bot.C.PLATFORM_META)
        conn.executescript(Path("migrations/phase15_streamer_effect_intents.sql").read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO streamers(guild_id,user_id,platforms) VALUES(1,2,'{\"twitch\":\"handle\"}')",
        )
    return path


def _insert_intent(path, snapshot):
    return effects.reserve(path, 1, 2, "sync", snapshot, ("creator:2",))


def _intent_states(path, token):
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT state FROM streamer_effect_intents WHERE intent_id=? ORDER BY resource_key",
            (token,),
        ).fetchall()


def test_concurrent_reservation_is_single_winner_and_unknown_never_expires(database):
    snapshot = effects.creator_snapshot(database, 1, 2)
    barrier = Barrier(2)

    def attempt():
        barrier.wait()
        try:
            return _insert_intent(database, snapshot)
        except effects.Conflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        tokens = list(pool.map(lambda _unused: attempt(), range(2)))
    token = next(item for item in tokens if item)
    assert sum(item is not None for item in tokens) == 1
    assert effects.mark_unknown(database, 1, token, "synthetic timeout")
    with pytest.raises(effects.Conflict):
        _insert_intent(database, snapshot)
    assert _intent_states(database, token) == [("unknown",)]


def test_pending_intent_guards_all_creator_writers(database):
    snapshot = effects.creator_snapshot(database, 1, 2)
    token = _insert_intent(database, snapshot)
    with sqlite3.connect(database) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="manual review"):
            conn.execute("UPDATE streamers SET platforms='{}' WHERE guild_id=1 AND user_id=2")
        assert conn.execute(
            "SELECT platforms FROM streamers WHERE guild_id=1 AND user_id=2",
        ).fetchone() == ('{"twitch":"handle"}',)
    assert effects.mark_unknown(database, 1, token, "test")
    with sqlite3.connect(database) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="manual review"):
            conn.execute("DELETE FROM streamers WHERE guild_id=1 AND user_id=2")


def test_reserved_role_resource_blocks_assignment_to_another_creator(database):
    snapshot = effects.creator_snapshot(database, 1, 2)
    token = effects.reserve(
        database, 1, 2, "register_role", snapshot, ("creator:2", "role:500"),
    )
    with sqlite3.connect(database) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="manual review"):
            conn.execute(
                "INSERT INTO streamers(guild_id,user_id,followers_role_id,live_until) "
                "VALUES(1,3,500,0)",
            )
    assert effects.mark_unknown(database, 1, token, "synthetic role review fence")


def test_category_snapshot_covers_legacy_and_mapped_channel_owners(database):
    with sqlite3.connect(database) as conn:
        conn.execute(
            "UPDATE streamers SET ch_live=600 WHERE guild_id=1 AND user_id=2",
        )
        conn.execute(
            "INSERT INTO streamer_channels(guild_id,user_id,platform,kind,channel_id,active) "
            "VALUES(1,2,'twitch','live',600,1)",
        )
    snapshot = effects.category_snapshot(database, 1, 700, (600,))
    creator_refs, channel_refs = snapshot
    assert len(creator_refs) == 1 and creator_refs[0][1] == 2
    assert len(channel_refs) == 1 and channel_refs[0][4:] == (600, 1)
    token = effects.reserve(
        database, 1, 0, "retire_category", snapshot,
        ("category:700", "channel:600"), snapshot_kind="category", resource_id=700,
        snapshot_channel_ids=(600,),
    )
    with sqlite3.connect(database) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="manual review"):
            conn.execute("UPDATE streamer_channels SET active=0 WHERE guild_id=1 AND channel_id=600")
        with pytest.raises(sqlite3.IntegrityError, match="manual review"):
            conn.execute("UPDATE streamers SET ch_live=NULL WHERE guild_id=1 AND user_id=2")
    assert effects.mark_unknown(database, 1, token, "synthetic review fence")


@pytest.mark.asyncio
async def test_sync_reserves_once_and_discord_can_take_begin_immediate(database):
    member = SimpleNamespace(id=2, name="Creator", display_name="Creator")
    started = asyncio.Event()
    release = asyncio.Event()
    calls = {"categories": 0, "channels": 0, "locks": 0}

    class FakeText:
        def __init__(self, identifier, category, name, topic):
            self.id = identifier
            self.category = category
            self.category_id = category.id
            self.name = name
            self.topic = topic
            self.overwrites = {}
            self.slowmode_delay = 0

    class FakeCategory:
        def __init__(self, guild, identifier, name, overwrites):
            self.guild = guild
            self.id = identifier
            self.name = name
            self.overwrites = overwrites
            self.text_channels = []
            self.channels = self.text_channels

        async def create_text_channel(self, name, *, topic, slowmode_delay, overwrites, reason):
            del slowmode_delay, overwrites, reason
            calls["channels"] += 1
            _assert_separate_write_lock(database, calls)
            channel = FakeText(400 + calls["channels"], self, name, topic)
            self.text_channels.append(channel)
            self.guild.text_channels.append(channel)
            return channel

    class FakeGuild:
        id = 1

        def __init__(self):
            self.categories = []
            self.text_channels = []

        def get_channel(self, identifier):
            return next((obj for obj in [*self.categories, *self.text_channels] if obj.id == identifier), None)

        def get_member(self, identifier):
            return member if identifier == member.id else None

        async def create_category(self, name, *, overwrites, reason):
            del reason
            calls["categories"] += 1
            _assert_separate_write_lock(database, calls)
            category = FakeCategory(self, 300 + calls["categories"], name, overwrites)
            self.categories.append(category)
            started.set()
            await release.wait()
            return category

    guild = FakeGuild()
    with (
        patch.object(bot.C, "DB_FILE", database),
        patch.object(bot.discord, "CategoryChannel", FakeCategory),
        patch.object(bot.discord, "TextChannel", FakeText),
        patch.object(bot, "stream_channel_ows", return_value={}),
        patch.object(bot, "_order_channels", new=AsyncMock()),
    ):
        first = asyncio.create_task(bot._sync_streamer_platform_channels(guild, 2, member))
        await asyncio.wait_for(started.wait(), timeout=5)
        second = await bot._sync_streamer_platform_channels(guild, 2, member)
        assert second and "تعارض" in second[0]
        release.set()
        first_errors = await asyncio.wait_for(first, timeout=5)

    assert first_errors == []
    assert calls == {"categories": 1, "channels": 1, "locks": 2}
    with sqlite3.connect(database) as conn:
        assert conn.execute(
            "SELECT platform,kind,channel_id,active FROM streamer_channels WHERE guild_id=1 AND user_id=2",
        ).fetchall() == [("twitch", "live", 401, 1)]
        assert conn.execute(
            "SELECT state FROM streamer_effect_intents WHERE guild_id=1 AND user_id=2 ORDER BY created_at",
        ).fetchall() == [("done",), ("done",)]


def _assert_separate_write_lock(path, calls):
    with sqlite3.connect(path, timeout=0.1, isolation_level=None) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()
    calls["locks"] += 1


@pytest.mark.asyncio
async def test_ambiguous_discord_create_is_fenced_and_not_retried(database):
    member = SimpleNamespace(id=2, name="Creator", display_name="Creator")
    calls = {"create": 0}

    class FakeText:
        def __init__(self, identifier, category, name, topic):
            self.id, self.category, self.category_id = identifier, category, category.id
            self.name, self.topic = name, topic
            self.overwrites = {}
            self.slowmode_delay = 0

    class FakeCategory:
        def __init__(self, guild, identifier, name, overwrites):
            self.guild, self.id, self.name, self.overwrites = guild, identifier, name, overwrites
            self.text_channels = []
            self.channels = self.text_channels

        async def create_text_channel(self, name, *, topic, slowmode_delay, overwrites, reason):
            del slowmode_delay, overwrites, reason
            calls["create"] += 1
            channel = FakeText(499, self, name, topic)
            self.text_channels.append(channel)
            self.guild.text_channels.append(channel)
            raise TimeoutError("synthetic lost response after create")

    class FakeGuild:
        id = 1

        def __init__(self):
            self.categories = []
            self.text_channels = []

        def get_channel(self, identifier):
            return next((obj for obj in [*self.categories, *self.text_channels] if obj.id == identifier), None)

        def get_member(self, identifier):
            return member if identifier == member.id else None

        async def create_category(self, name, *, overwrites, reason):
            del reason
            category = FakeCategory(self, 300, name, overwrites)
            self.categories.append(category)
            return category

    guild = FakeGuild()
    with (
        patch.object(bot.C, "DB_FILE", database),
        patch.object(bot.discord, "CategoryChannel", FakeCategory),
        patch.object(bot.discord, "TextChannel", FakeText),
        patch.object(bot, "stream_channel_ows", return_value={}),
        patch.object(bot, "_order_channels", new=AsyncMock()),
    ):
        first = await bot._sync_streamer_platform_channels(guild, 2, member)
        second = await bot._sync_streamer_platform_channels(guild, 2, member)

    assert calls["create"] == 1
    assert "غير مؤكدة" in first[0]
    assert "تعارض" in second[0]
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM streamer_channels").fetchone() == (0,)
        assert conn.execute(
            "SELECT state,detail FROM streamer_effect_intents WHERE guild_id=1 AND user_id=2",
        ).fetchall()[0][0] == "unknown"


def test_stale_snapshot_and_finalization_failure_become_unknown(database):
    snapshot = effects.creator_snapshot(database, 1, 2)
    token = _insert_intent(database, snapshot)
    with sqlite3.connect(database) as conn:
        conn.execute("DROP TRIGGER streamer_effect_guard_streamers_update")
        conn.execute("UPDATE streamers SET platforms='{}' WHERE guild_id=1 AND user_id=2")
    assert not effects.finish_sync(
        database, 1, 2, token, snapshot, creator_update=(300, None, None, None),
    )
    assert _intent_states(database, token) == [("unknown",)]


def test_failed_mapping_commit_rolls_back_and_fences_the_unknown_effect(database):
    snapshot = effects.creator_snapshot(database, 1, 2)
    token = _insert_intent(database, snapshot)
    with sqlite3.connect(database) as conn:
        conn.execute(
            "CREATE TRIGGER fail_streamer_mapping BEFORE INSERT ON streamer_channels "
            "BEGIN SELECT RAISE(ABORT,'synthetic mapping failure'); END",
        )
    with pytest.raises(effects.OutcomeUnknown):
        effects.finish_sync(
            database, 1, 2, token, snapshot,
            upserts=(("twitch", "live", 400),),
            creator_update=(300, 400, None, 400),
        )
    with sqlite3.connect(database) as conn:
        assert conn.execute("SELECT COUNT(*) FROM streamer_channels").fetchone() == (0,)
    assert _intent_states(database, token) == [("unknown",)]


def test_same_named_but_altered_trigger_blocks_all_streamer_effects(database):
    snapshot = effects.creator_snapshot(database, 1, 2)
    assert effects.protocol_ready(database)
    with sqlite3.connect(database) as conn:
        conn.execute('DROP TRIGGER streamer_effect_guard_streamers_update')
        conn.execute('''CREATE TRIGGER streamer_effect_guard_streamers_update
                        BEFORE UPDATE ON streamers BEGIN SELECT 1; END''')
    assert not effects.protocol_ready(database)
    with pytest.raises(effects.Conflict, match='protocol missing or altered'):
        _insert_intent(database, snapshot)
    with sqlite3.connect(database) as conn:
        assert conn.execute('SELECT COUNT(*) FROM streamer_effect_intents').fetchone() == (0,)


@pytest.mark.asyncio
async def test_corrupt_streamer_protocol_stops_before_discord_changes(database):
    member = SimpleNamespace(display_name='creator', name='creator', roles=[])
    guild = SimpleNamespace(id=1, get_member=lambda _: member, create_role=AsyncMock())
    with sqlite3.connect(database) as conn:
        conn.execute('DROP TRIGGER streamer_effect_guard_channels_delete')
        conn.execute('''CREATE TRIGGER streamer_effect_guard_channels_delete
                        BEFORE DELETE ON streamer_channels BEGIN SELECT 1; END''')
    with patch.object(bot.C, 'DB_FILE', database):
        result = await bot.create_streamer_hub(guild, 2)
    assert 'لم نغيّر Discord' in result
    guild.create_role.assert_not_awaited()
