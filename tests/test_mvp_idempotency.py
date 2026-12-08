"""Regression tests for idempotent periodic MVP announcements and rewards."""
import importlib  # Deferred until the synthetic DB path is set.
import asyncio
import atexit
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-mvp-idempotency-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "bot.db")

bot = importlib.import_module('bot')

features = bot.F


class FakeAnnouncementChannel:
    def __init__(self, bot_member, channel_id):
        self.id = channel_id
        self.mention = "#announcements"
        self.bot_member = bot_member
        self.messages = []
        self.history_calls = 0
        self.read_history = True
        self.fail_after_accept_once = False
        self.send = AsyncMock(side_effect=self._send)

    async def _send(self, **kwargs):
        message = SimpleNamespace(
            id=500 + len(self.messages),
            author=self.bot_member,
            embeds=[kwargs["embed"]],
        )
        self.messages.append(message)
        if self.fail_after_accept_once:
            self.fail_after_accept_once = False
            raise TimeoutError("simulated lost response after Discord accepted the message")
        return message

    def history(self, *, after=None, limit=None):
        self.history_calls += 1
        async def iterate():
            messages = list(reversed(self.messages))
            if limit is not None:
                messages = messages[:limit]
            for message in messages:
                yield message
        return iterate()

    def permissions_for(self, member):
        return SimpleNamespace(
            view_channel=True, read_message_history=self.read_history,
            send_messages=True, attach_files=True)


class MvpIdempotencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._db_dir = tempfile.TemporaryDirectory(prefix="cb-mvp-state-")
        self.db_path = os.path.join(self._db_dir.name, "test.db")
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE guild_cfg (guild_id INTEGER PRIMARY KEY, data TEXT NOT NULL DEFAULT '{}')")
        features.init_feature_tables(self.db)
        self.db.execute("""CREATE TABLE mvp_period_runs (
            guild_id INTEGER NOT NULL,
            period_kind TEXT NOT NULL,
            period_key TEXT NOT NULL,
            winner_id INTEGER NOT NULL,
            points INTEGER NOT NULL,
            announcement_channel_id INTEGER NOT NULL,
            channel_resolution_required INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            message_id INTEGER,
            send_attempted_at REAL,
            lease_until REAL NOT NULL DEFAULT 0,
            reward_applied INTEGER NOT NULL DEFAULT 0,
            legacy_reward_unknown INTEGER NOT NULL DEFAULT 0,
            alert_sent INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (guild_id, period_kind, period_key))""")
        self.db.commit()

        self.bot_member = SimpleNamespace(id=999)
        self.winner = SimpleNamespace(
            id=21, bot=False, mention="<@21>", display_name="MVP Winner")
        self.channel = FakeAnnouncementChannel(self.bot_member, channel_id=900)
        self.alternate_channel = FakeAnnouncementChannel(self.bot_member, channel_id=901)
        self.channels = {900: self.channel, 901: self.alternate_channel}
        self.guild = SimpleNamespace(
            id=77,
            me=self.bot_member,
            get_member=lambda user_id: self.winner if user_id == self.winner.id else None,
            fetch_member=AsyncMock(return_value=self.winner),
            get_channel=lambda channel_id: self.channels.get(channel_id),
        )
        self.now = datetime(2026, 12, 4, 22, 0, tzinfo=bot.C.BOT_TZ)

    def tearDown(self):
        self.db.close()
        self._db_dir.cleanup()

    def _restart_db(self):
        self.db.close()
        self.db = sqlite3.connect(self.db_path, check_same_thread=False)
        self.db.execute("PRAGMA busy_timeout=15000")

    @contextmanager
    def runtime(self, *extra_patchers):
        with ExitStack() as stack:
            stack.enter_context(patch.object(bot, "_db", self.db))
            stack.enter_context(patch.object(bot.C, "DB_FILE", self.db_path))
            stack.enter_context(patch.object(features, "db", self.db))
            stack.enter_context(patch.object(bot.bot._connection, "_guilds", {77: self.guild}))
            stack.enter_context(patch.object(bot.C, "now_cairo", return_value=self.now))
            stack.enter_context(patch.object(bot, "find_text_channel", return_value=self.channel))
            stack.enter_context(patch.object(bot, "_resolve_mvp_winner", return_value=(self.winner, 1234)))
            stack.enter_context(patch.object(
                bot, "make_mvp_card", new=AsyncMock(return_value=io.BytesIO(b"test-image"))))
            stack.enter_context(patch.object(bot, "push_presence_alert"))
            for patcher in extra_patchers:
                stack.enter_context(patcher)
            yield

    async def _run_scheduler(self, *extra_patchers):
        with self.runtime(*extra_patchers):
            await bot.mvp_spotlight_task.coro()

    def _weekly_points(self):
        return self.db.execute(
            "SELECT streak_shield, gg_points FROM user_cosmetics WHERE guild_id=77 AND user_id=21"
        ).fetchone()

    def _cfg(self):
        row = self.db.execute("SELECT data FROM guild_cfg WHERE guild_id=77").fetchone()
        return json.loads(row[0]) if row else {}

    def test_startup_creates_durable_mvp_period_state_schema(self):
        columns = {row[1] for row in bot._db.execute("PRAGMA table_info(mvp_period_runs)")}
        self.assertTrue({"winner_id", "announcement_channel_id", "status", "message_id",
                         "channel_resolution_required", "reward_applied",
                         "legacy_reward_unknown"}.issubset(columns))

    def test_legacy_schema_migration_marks_only_open_runs_for_channel_resolution(self):
        legacy_db = sqlite3.connect(":memory:")
        legacy_db.execute("""CREATE TABLE mvp_period_runs (
            guild_id INTEGER NOT NULL, period_kind TEXT NOT NULL, period_key TEXT NOT NULL,
            winner_id INTEGER NOT NULL, points INTEGER NOT NULL, status TEXT NOT NULL,
            message_id INTEGER, send_attempted_at REAL, lease_until REAL NOT NULL DEFAULT 0,
            reward_applied INTEGER NOT NULL DEFAULT 0, legacy_reward_unknown INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL, updated_at REAL NOT NULL,
            PRIMARY KEY (guild_id, period_kind, period_key))""")
        for status, attempted_at in (("pending", None), ("pending", 123.0), ("sending", 123.0), ("sent", 123.0)):
            legacy_db.execute(
                "INSERT INTO mvp_period_runs "
                "(guild_id, period_kind, period_key, winner_id, points, status, send_attempted_at, created_at, updated_at) "
                "VALUES (77, 'weekly', ?, 21, 100, ?, ?, 1, 1)",
                (f"2026-W{len(legacy_db.execute('SELECT 1 FROM mvp_period_runs').fetchall()) + 1:02d}",
                 status, attempted_at))

        self.assertTrue(hasattr(bot, "_migrate_mvp_period_schema"),
                        "legacy MVP database migration is missing")
        bot._migrate_mvp_period_schema(legacy_db)

        rows = legacy_db.execute(
            "SELECT status, send_attempted_at, announcement_channel_id, channel_resolution_required "
            "FROM mvp_period_runs ORDER BY rowid").fetchall()
        self.assertEqual(rows, [
            ("pending", None, 0, 1), ("pending", 123.0, 0, 1),
            ("sending", 123.0, 0, 1), ("sent", 123.0, 0, 0),
        ])
        legacy_db.close()

    async def test_claim_storage_failure_never_dispatches_announcement(self):
        with self.runtime(patch.object(bot.mvp_transitions, "claim_send", side_effect=sqlite3.OperationalError("test"))):
            await bot.mvp_spotlight_task.coro()
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.db.execute("SELECT status FROM mvp_period_runs").fetchone(), ("pending",))

    async def test_finalize_storage_failure_keeps_sending_state(self):
        with self.runtime(patch.object(bot.mvp_transitions, "finalize_send", side_effect=sqlite3.OperationalError("test"))):
            await bot.mvp_spotlight_task.coro()
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.db.execute("SELECT status FROM mvp_period_runs").fetchone(), ("sending",))

    async def test_retry_after_config_write_failure_does_not_repeat_announcement_or_reward(self):
        real_cfg_update = bot.cfg_update
        attempts = 0

        def fail_first_config_write(guild_id, update):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("simulated interruption before period marker save")
            return real_cfg_update(guild_id, update)

        updater = patch.object(bot, "cfg_update", side_effect=fail_first_config_write)
        with self.assertLogs(bot.log, level="ERROR"):
            await self._run_scheduler(updater)
        self._restart_db()
        await self._run_scheduler(updater)

        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual(self._weekly_points(), (1, 35))
        self.assertEqual(self._cfg().get("last_weekly_mvp"), "2026-W49")

    async def test_accepted_message_with_lost_response_is_reconciled_before_retry(self):
        self.channel.fail_after_accept_once = True
        with self.assertLogs(bot.log, level="ERROR"):
            await self._run_scheduler()
        self._restart_db()

        # Simulate the retry after the in-flight lease expired while the accepted message remains in history.
        self.db.execute(
            "UPDATE mvp_period_runs SET lease_until=0 WHERE guild_id=77 AND period_kind='weekly'")
        self.db.commit()
        self.now = datetime(2026, 12, 6, 12, 0, tzinfo=bot.C.BOT_TZ)
        await self._run_scheduler()

        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual(len(self.channel.messages), 1)
        self.assertEqual(self._weekly_points(), (1, 35))
        self.assertEqual(self._cfg().get("last_weekly_mvp"), "2026-W49")

    async def test_history_lookup_failure_never_causes_blind_resend(self):
        self.channel.fail_after_accept_once = True
        with self.assertLogs(bot.log, level="ERROR"):
            await self._run_scheduler()
        self._restart_db()
        self.db.execute(
            "UPDATE mvp_period_runs SET lease_until=0 WHERE guild_id=77 AND period_kind='weekly'")
        self.db.commit()

        def unavailable_history(**kwargs):
            raise PermissionError("simulated missing history permission")

        self.channel.history = unavailable_history
        with self.assertLogs(bot.log, level="ERROR"):
            await self._run_scheduler()

        self.assertEqual(self.channel.send.await_count, 1)
        self.assertIsNone(self._weekly_points())
        self.assertIsNone(self._cfg().get("last_weekly_mvp"))

    async def test_period_requires_history_permission_before_first_send(self):
        self.channel.read_history = False

        await self._run_scheduler()

        self.assertEqual(self.channel.send.await_count, 0)
        self.assertIsNone(self._weekly_points())
        status = self.db.execute(
            "SELECT status FROM mvp_period_runs WHERE guild_id=77 AND period_kind='weekly'").fetchone()
        self.assertEqual(status, ("pending",))

    async def test_old_pending_run_without_attempt_can_bind_current_channel(self):
        self.db.execute(
            "INSERT INTO mvp_period_runs "
            "(guild_id, period_kind, period_key, winner_id, points, announcement_channel_id, "
            "channel_resolution_required, status, created_at, updated_at) "
            "VALUES (77, 'weekly', '2026-W49', 21, 1234, 0, 1, 'pending', 1, 1)")
        self.db.commit()
        fetch_channel = AsyncMock(return_value=self.channel)

        await self._run_scheduler(
            patch.object(bot.bot, "get_channel", return_value=None),
            patch.object(bot.bot, "fetch_channel", new=fetch_channel))

        self.assertEqual(self.channel.send.await_count, 1)
        fetch_channel.assert_not_awaited()
        state = self.db.execute(
            "SELECT announcement_channel_id, channel_resolution_required, status "
            "FROM mvp_period_runs WHERE guild_id=77 AND period_kind='weekly'").fetchone()
        self.assertEqual(state, (900, 0, "done"))

    async def test_old_inflight_run_without_channel_stops_for_manual_reconciliation(self):
        self.db.execute(
            "INSERT INTO mvp_period_runs "
            "(guild_id, period_kind, period_key, winner_id, points, announcement_channel_id, "
            "channel_resolution_required, status, send_attempted_at, lease_until, created_at, updated_at) "
            "VALUES (77, 'weekly', '2026-W49', 21, 1234, 0, 1, 'sending', 1, 0, 1, 1)")
        self.db.commit()
        fetch_channel = AsyncMock(side_effect=LookupError("channel ID is unknown"))

        with self.assertLogs(bot.log, level="ERROR") as logs:
            await self._run_scheduler(
                patch.object(bot.bot, "get_channel", return_value=None),
                patch.object(bot.bot, "fetch_channel", new=fetch_channel))

        self.assertIn("manual reconciliation required", "\n".join(logs.output))
        fetch_channel.assert_not_awaited()
        self.assertEqual(self.channel.send.await_count, 0)
        state = self.db.execute(
            "SELECT status, channel_resolution_required FROM mvp_period_runs "
            "WHERE guild_id=77 AND period_kind='weekly'").fetchone()
        self.assertEqual(state, ("sending", 1))

    async def test_channel_change_still_reconciles_in_the_original_channel(self):
        self.channel.fail_after_accept_once = True
        with self.assertLogs(bot.log, level="ERROR"):
            await self._run_scheduler()
        self._restart_db()
        self.db.execute(
            "UPDATE mvp_period_runs SET lease_until=0 WHERE guild_id=77 AND period_kind='weekly'")
        self.db.commit()

        with self.runtime(patch.object(
                bot, "find_text_channel", return_value=self.alternate_channel)):
            await bot.mvp_spotlight_task.coro()

        self.assertEqual(self.channel.history_calls, 2)
        self.assertEqual(self.alternate_channel.send.await_count, 0)
        self.assertEqual(self._weekly_points(), (1, 35))

    async def test_sent_period_reward_recovers_even_if_winner_left_guild(self):
        self.db.execute(
            "INSERT INTO mvp_period_runs "
            "(guild_id, period_kind, period_key, winner_id, points, announcement_channel_id, "
            "channel_resolution_required, status, created_at, updated_at) "
            "VALUES (77, 'weekly', '2026-W49', 21, 1234, 0, 1, 'sent', 1, 1)")
        self.db.commit()
        self.guild.get_member = lambda user_id: None
        self.guild.fetch_member = AsyncMock(side_effect=LookupError("member left guild"))

        fetch_channel = AsyncMock(side_effect=LookupError("sent state needs no channel"))
        with self.runtime(
                patch.object(bot, "find_text_channel", return_value=None),
                patch.object(bot.bot, "get_channel", return_value=None),
                patch.object(bot.bot, "fetch_channel", new=fetch_channel)):
            await bot.mvp_spotlight_task.coro()

        self.assertEqual(self._weekly_points(), (1, 35))
        fetch_channel.assert_not_awaited()
        state = self.db.execute(
            "SELECT status, reward_applied FROM mvp_period_runs "
            "WHERE guild_id=77 AND period_kind='weekly'").fetchone()
        self.assertEqual(state, ("done", 1))

    async def test_legacy_unmarked_card_is_reconciled_without_reposting(self):
        legacy_embed = bot.discord.Embed(
            title="⭐ نجم الأسبوع في كلان الأخوة ｜ Weekly MVP",
            description="> 📅 الفترة: **Week 49 • 2026**")
        legacy_embed.set_footer(text=f"{bot.C.SERVER_NAME} • MVP Spotlight")
        self.channel.messages.append(SimpleNamespace(
            id=450, author=self.bot_member, embeds=[legacy_embed]))

        await self._run_scheduler()

        self.assertEqual(self.channel.send.await_count, 0)
        self.assertIsNone(self._weekly_points())
        self.assertEqual(self._cfg().get("last_weekly_mvp"), "2026-W49")
        state = self.db.execute(
            "SELECT status, message_id, reward_applied, legacy_reward_unknown FROM mvp_period_runs "
            "WHERE guild_id=77 AND period_kind='weekly'").fetchone()
        self.assertEqual(state, ("done", 450, 0, 1))

    async def test_unrelated_embed_with_mvp_footer_does_not_block_period_announcement(self):
        unrelated = bot.discord.Embed(
            title="ملخص النشاط",
            description="> 📅 الفترة: **Week 49 • 2026**")
        unrelated.set_footer(text=f"{bot.C.SERVER_NAME} • MVP Spotlight")
        self.channel.messages.append(SimpleNamespace(
            id=451, author=self.bot_member, embeds=[unrelated]))

        await self._run_scheduler()

        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual(self._weekly_points(), (1, 35))

    async def test_reward_failure_stays_recoverable_and_does_not_finalize_period(self):
        real_reward = features.grant_mvp_reward
        attempts = 0

        def fail_first_reward(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("simulated reward transaction failure")
            return real_reward(*args, **kwargs)

        reward = patch.object(features, "grant_mvp_reward", side_effect=fail_first_reward)
        with self.assertLogs(bot.log, level="ERROR"):
            await self._run_scheduler(reward)
        self._restart_db()
        self.assertIsNone(self._weekly_points())
        self.assertIsNone(self._cfg().get("last_weekly_mvp"))

        await self._run_scheduler(reward)

        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual(self._weekly_points(), (1, 35))
        self.assertEqual(self._cfg().get("last_weekly_mvp"), "2026-W49")

    async def test_reward_commit_survives_caller_failure_without_duplicate_reward(self):
        real_reward = features.grant_mvp_reward
        attempts = 0

        def commit_then_lose_result(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            result = real_reward(*args, **kwargs)
            if attempts == 1:
                raise RuntimeError("simulated interruption after reward commit")
            return result

        reward = patch.object(features, "grant_mvp_reward", side_effect=commit_then_lose_result)
        with self.assertLogs(bot.log, level="ERROR"):
            await self._run_scheduler(reward)
        self._restart_db()
        self.assertEqual(self._weekly_points(), (1, 35))
        self.assertIsNone(self._cfg().get("last_weekly_mvp"))

        await self._run_scheduler(reward)

        self.assertEqual(attempts, 1)
        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual(self._weekly_points(), (1, 35))
        self.assertEqual(self._cfg().get("last_weekly_mvp"), "2026-W49")

    def test_monthly_reward_is_durable_and_idempotent_for_one_period(self):
        self.db.execute(
            "INSERT INTO mvp_period_runs "
            "(guild_id, period_kind, period_key, winner_id, points, announcement_channel_id, "
            "status, created_at, updated_at) "
            "VALUES (77, 'monthly', '2026-11', 21, 9000, 900, 'sent', 1, 1)")
        self.db.commit()

        with patch.object(features, "db", self.db):
            features.grant_mvp_reward(77, 21, "monthly", period_key="2026-11")
            features.grant_mvp_reward(77, 21, "monthly", period_key="2026-11")

        row = self.db.execute(
            "SELECT streak_shield, gg_points, owned_frames FROM user_cosmetics "
            "WHERE guild_id=77 AND user_id=21").fetchone()
        self.assertEqual(row[:2], (2, 100))
        self.assertTrue(json.loads(row[2]))
        self._restart_db()
        reward_state = self.db.execute(
            "SELECT reward_applied FROM mvp_period_runs "
            "WHERE guild_id=77 AND period_kind='monthly' AND period_key='2026-11'").fetchone()
        self.assertEqual(reward_state, (1,))

    def test_unknown_legacy_reward_cannot_be_issued_automatically(self):
        self.db.execute(
            "INSERT INTO mvp_period_runs "
            "(guild_id, period_kind, period_key, winner_id, points, announcement_channel_id, "
            "status, legacy_reward_unknown, created_at, updated_at) "
            "VALUES (77, 'weekly', '2026-W49', 21, 1234, 900, 'done', 1, 1, 1)")
        self.db.commit()

        with (patch.object(features, "db", self.db),
              self.assertRaisesRegex(RuntimeError, "legacy reward is ambiguous")):
            features.grant_mvp_reward(77, 21, "weekly", period_key="2026-W49")

        self.assertIsNone(self._weekly_points())

    async def test_busy_history_at_safety_cap_refuses_to_assume_no_prior_card(self):
        self.channel.messages.extend(
            SimpleNamespace(id=1000 + index, author=self.bot_member, embeds=[])
            for index in range(1000)
        )

        with self.assertLogs(bot.log, level="ERROR"):
            await self._run_scheduler()

        self.assertEqual(self.channel.send.await_count, 0)
        status = self.db.execute(
            "SELECT status FROM mvp_period_runs WHERE guild_id=77 AND period_kind='weekly'").fetchone()
        self.assertEqual(status, ("pending",))

    async def test_slow_card_build_cannot_expire_a_claim_and_duplicate_the_send(self):
        card_started = asyncio.Event()
        release_card = asyncio.Event()

        async def delayed_card(*args):
            card_started.set()
            await release_card.wait()
            return io.BytesIO(b"delayed-test-image")

        with self.runtime(patch.object(bot, "make_mvp_card", new=delayed_card)):
            first = asyncio.create_task(bot.mvp_spotlight_task.coro())
            await asyncio.wait_for(card_started.wait(), timeout=1)
            self.db.execute(
                "UPDATE mvp_period_runs SET lease_until=0 WHERE guild_id=77 AND period_kind='weekly'")
            self.db.commit()
            second = asyncio.create_task(bot.mvp_spotlight_task.coro())
            await asyncio.sleep(0)
            release_card.set()
            await asyncio.gather(first, second)

        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual(self._weekly_points(), (1, 35))

    async def test_concurrent_scheduler_runs_claim_one_announcement(self):
        send_started = asyncio.Event()
        allow_send_to_finish = asyncio.Event()

        async def delayed_send(**kwargs):
            message = SimpleNamespace(
                id=500 + len(self.channel.messages),
                author=self.bot_member,
                embeds=[kwargs["embed"]],
            )
            self.channel.messages.append(message)
            send_started.set()
            await allow_send_to_finish.wait()
            return message

        self.channel.send = AsyncMock(side_effect=delayed_send)
        with self.runtime():
            first = asyncio.create_task(bot.mvp_spotlight_task.coro())
            await asyncio.wait_for(send_started.wait(), timeout=1)
            second = asyncio.create_task(bot.mvp_spotlight_task.coro())
            await asyncio.sleep(0)
            allow_send_to_finish.set()
            await asyncio.gather(first, second)

        self.assertEqual(self.channel.send.await_count, 1)
        self.assertEqual(self._weekly_points(), (1, 35))

    async def test_expired_attempt_absent_from_history_never_resends(self):
        self.db.execute(
            "INSERT INTO mvp_period_runs "
            "(guild_id, period_kind, period_key, winner_id, points, announcement_channel_id, "
            "status, send_attempted_at, lease_until, created_at, updated_at) "
            "VALUES (77, 'weekly', '2026-W49', 21, 1234, 900, 'sending', 1, 0, 1, 1)")
        self.db.commit()
        with self.runtime(), self.assertLogs(bot.log, level="ERROR"):
            await asyncio.gather(bot.mvp_spotlight_task.coro(), bot.mvp_spotlight_task.coro())
        self.channel.send.assert_not_awaited()
        self.assertIsNone(self._weekly_points())
        self.assertEqual(self.db.execute("SELECT status FROM mvp_period_runs").fetchone(), ("sending",))

    async def test_previously_reopened_pending_attempt_never_resends(self):
        self.db.execute(
            "INSERT INTO mvp_period_runs "
            "(guild_id, period_kind, period_key, winner_id, points, announcement_channel_id, "
            "status, send_attempted_at, lease_until, created_at, updated_at) "
            "VALUES (77, 'weekly', '2026-W49', 21, 1234, 900, 'pending', 1, 0, 1, 1)")
        self.db.commit()
        with self.assertLogs(bot.log, level="ERROR"):
            await self._run_scheduler()
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.db.execute("SELECT status FROM mvp_period_runs").fetchone(), ("pending",))
