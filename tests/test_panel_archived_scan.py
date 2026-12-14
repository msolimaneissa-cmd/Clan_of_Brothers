"""Archive discovery is bounded, read-only and fails closed on incomplete results."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-panel-archive-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')
panel_publish_store = importlib.import_module('panel_publish_store')


def message(mid=1):
    embed = discord.Embed(title="Old")
    bot._apply_panel_marker(embed, "gate")
    return SimpleNamespace(id=mid, author=SimpleNamespace(id=77), embeds=[embed], components=[],
                           edit=AsyncMock(), delete=AsyncMock())


class Thread:
    def __init__(self, channel_id, messages=(), archived=True, history_error=False):
        self.id, self.name, self.archived = channel_id, "thread", archived
        self.messages = list(messages)
        self.history_error = history_error
        self.edit = AsyncMock()
        self.send = AsyncMock()
        self.fetch_message = AsyncMock(return_value=self.messages[0] if self.messages else None)

    async def history(self, *, limit):
        if self.history_error:
            raise OSError("unavailable")
        for value in self.messages[:limit]:
            yield value


class TextChannel(Thread):
    def __init__(self, channel_id, messages=(), public=(), private=(), fail_private=False):
        super().__init__(channel_id, messages, archived=False)
        self.public, self.private, self.fail_private = list(public), list(private), fail_private
        self.archive_calls = []

    async def archived_threads(self, *, private=False, limit=100):
        self.archive_calls.append((private, limit))
        if private and self.fail_private:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no access")
        for thread in (self.private if private else self.public)[:limit]:
            yield thread


class ForumChannel:
    def __init__(self, threads=()):
        self.threads = list(threads)
        self.limits = []

    async def archived_threads(self, *, limit=100):
        self.limits.append(limit)
        for thread in self.threads[:limit]:
            yield thread


class ArchivedPanelScanTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.msg = message()
        self.public = Thread(20, [self.msg])
        self.private = Thread(21)
        self.forum_thread = Thread(22)
        self.parent = TextChannel(10, public=[self.public], private=[self.private])
        self.forum = ForumChannel([self.forum_thread])
        self.guild = SimpleNamespace(id=30, text_channels=[self.parent], threads=[], forums=[self.forum])
        self.guild.active_threads = AsyncMock(return_value=[])
        self.patches = [patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=77))),
                        patch.object(bot, "_panel_audit_signatures", return_value={"gate": ({"gate:id"}, "gate")}),
                        patch.object(bot, "_panel_recovery_target", return_value=self.parent),
                        patch.object(bot, "get_cfg", return_value={"panels": {}}),
                        patch.object(bot, "_panel_attempt_status", new=AsyncMock(return_value=None)),
                        patch.object(bot, "save_cfg", side_effect=AssertionError("unexpected write"))]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_scans_archived_public_private_and_forum_without_mutation(self):
        found, failed, truncated = await bot._scan_panel_candidates(self.guild, "gate")
        self.assertEqual((found, failed, truncated), ([(20, 1, "marker")], 0, 0))
        self.assertEqual(self.parent.archive_calls, [(False, 51), (True, 51)])
        self.assertEqual(self.forum.limits, [51])
        self.msg.edit.assert_not_awaited()
        self.msg.delete.assert_not_awaited()
        self.public.edit.assert_not_awaited()
        self.public.send.assert_not_awaited()

    async def test_archived_candidate_is_visible_but_not_approved_or_unarchived(self):
        response, followup = SimpleNamespace(defer=AsyncMock()), SimpleNamespace(send=AsyncMock())
        interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=4),
                                      response=response, followup=followup)
        await bot.panel_recover_cmd.callback(interaction, "gate")
        self.assertIn("discord.com/channels/30/20/1", followup.send.await_args.args[0])
        self.assertIsNone(followup.send.await_args.kwargs["view"])
        self.public.edit.assert_not_awaited()
        self.msg.edit.assert_not_awaited()
        self.msg.delete.assert_not_awaited()

    async def test_private_archive_permission_failure_blocks_approval(self):
        self.parent.fail_private = True
        self.parent.messages = [self.msg]
        self.parent.public = []
        found, failed, truncated = await bot._scan_panel_candidates(self.guild, "gate")
        self.assertEqual(found, [(10, 1, "marker")])
        self.assertEqual((failed, truncated), (1, 0))
        response, followup = SimpleNamespace(defer=AsyncMock()), SimpleNamespace(send=AsyncMock())
        interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=4),
                                      response=response, followup=followup)
        await bot.panel_recover_cmd.callback(interaction, "gate")
        self.assertIsNone(followup.send.await_args.kwargs["view"])
        with self.assertRaises(RuntimeError):
            await bot._approve_panel_candidate(self.guild, "gate", 10, 1, None)

    async def test_truncated_archived_listing_blocks_approval(self):
        self.parent.messages = [self.msg]
        self.parent.public = [Thread(40 + index) for index in range(3)]
        with patch.object(bot, "_PANEL_ARCHIVE_LIMIT", 2):
            found, failed, truncated = await bot._scan_panel_candidates(self.guild, "gate")
            self.assertEqual(found, [(10, 1, "marker")])
            self.assertEqual((failed, truncated), (0, 1))
            with self.assertRaises(RuntimeError):
                await bot._approve_panel_candidate(self.guild, "gate", 10, 1, None)

    async def test_archive_history_failure_is_reported(self):
        self.public.history_error = True
        found, failed, truncated = await bot._scan_panel_candidates(self.guild, "gate")
        self.assertEqual((found, failed, truncated), ([], 1, 0))

    async def test_global_limit_and_conflicting_thread_state_are_reported(self):
        with patch.object(bot, "_PANEL_SCAN_CHANNEL_LIMIT", 2):
            _, failed, truncated = await bot._panel_scan_channels(self.guild)
        self.assertEqual(failed, 0)
        self.assertEqual(truncated, 1)
        self.guild.threads = [Thread(20, archived=False)]
        _, failed, _ = await bot._panel_scan_channels(self.guild)
        self.assertEqual(failed, 1)

    async def test_archived_registered_thread_never_sends_edits_or_unarchives(self):
        self.guild.threads = [self.public]
        cfg = {"panels": {"gate": {"ch": 20, "msg": 1}}}
        with (patch.object(bot, "get_cfg", return_value=cfg),
              patch.object(bot, "_get_static_panel_specs", return_value=[
                  ("configured", "gate", lambda: discord.Embed(title="Gate"), None, None)]),
              patch.object(bot, "_get_guide_panel_specs", return_value=[]),
              patch.object(bot, "find_text_channel", return_value=self.parent),
              patch.object(bot, "_sync_roles_panels", new=AsyncMock(return_value=(0, 0, [])))):
            stats, errors = await bot.run_panels_diff_update(self.guild)
        self.assertEqual(stats["changed"], 0)
        self.assertTrue(errors)
        self.public.fetch_message.assert_not_awaited()
        self.public.edit.assert_not_awaited()
        self.msg.edit.assert_not_awaited()

    async def test_fresh_thread_check_blocks_stale_cached_active_thread(self):
        cached = Thread(20, [self.msg], archived=False)
        fresh = Thread(20, [self.msg], archived=True)
        fresh.guild = self.guild
        self.guild.threads = [cached]
        self.guild.fetch_channel = AsyncMock(return_value=fresh)
        cfg = {"panels": {"gate": {"ch": 20, "msg": 1, "hash": "", "img_sha": ""}}}
        with (patch.object(bot.discord, "Thread", Thread), patch.object(bot, "get_cfg", return_value=cfg)):
            sender = await bot._panel_sender(cached, discord.Embed(title="Gate"), None, panel_key="gate")
            with self.assertRaises(RuntimeError):
                await bot.upsert_panel(self.guild, cached, "gate", sender)
        self.guild.fetch_channel.assert_awaited_once_with(20)
        cached.fetch_message.assert_not_awaited()
        fresh.fetch_message.assert_not_awaited()
        self.msg.edit.assert_not_awaited()
        cached.send.assert_not_awaited()
        fresh.edit.assert_not_awaited()

    async def test_fresh_active_thread_is_used_for_edit(self):
        cached = Thread(20, [self.msg], archived=False)
        fresh = Thread(20, [self.msg], archived=False)
        fresh.guild = self.guild
        self.guild.threads = [cached]
        self.guild.fetch_channel = AsyncMock(return_value=fresh)
        self.msg.content, self.msg.attachments = None, []
        self.msg.edit = AsyncMock(return_value=self.msg)
        cfg = {"panels": {"gate": {"ch": 20, "msg": 1, "hash": "", "img_sha": ""}}}
        with (patch.object(bot.discord, "Thread", Thread), patch.object(bot, "get_cfg", return_value=cfg),
              patch.object(bot, "cfg_update", side_effect=lambda _gid, fn: fn(cfg)),
              patch.object(bot, "save_cfg")):
            sender = await bot._panel_sender(cached, discord.Embed(title="Gate"), None, panel_key="gate")
            await bot.upsert_panel(self.guild, cached, "gate", sender)
        fresh.fetch_message.assert_awaited_once_with(1)
        self.msg.edit.assert_awaited_once()
        self.msg.delete.assert_not_awaited()
        cached.send.assert_not_awaited()
        fresh.send.assert_not_awaited()

    async def test_thread_verification_failure_does_not_edit(self):
        cached = Thread(20, [self.msg], archived=False)
        self.guild.fetch_channel = AsyncMock(side_effect=OSError("offline"))
        cfg = {"panels": {"gate": {"ch": 20, "msg": 1}}}
        with (patch.object(bot.discord, "Thread", Thread), patch.object(bot, "get_cfg", return_value=cfg)):
            sender = await bot._panel_sender(cached, discord.Embed(title="Gate"), None, panel_key="gate")
            with self.assertRaises(RuntimeError):
                await bot.upsert_panel(self.guild, cached, "gate", sender)
        self.msg.edit.assert_not_awaited()
        cached.send.assert_not_awaited()

    async def test_active_thread_endpoint_discovers_uncached_candidate(self):
        uncached = Thread(80, [self.msg], archived=False)
        self.parent.public = []
        self.guild.active_threads.return_value = [uncached]
        found, failed, truncated = await bot._scan_panel_candidates(self.guild, "gate")
        self.assertEqual((found, failed, truncated), ([(80, 1, "marker")], 0, 0))
        self.guild.active_threads.assert_awaited_once()
        self.msg.edit.assert_not_awaited()
        uncached.send.assert_not_awaited()

    async def test_active_endpoint_failure_blocks_recovery_and_publication(self):
        self.parent.messages = [self.msg]
        self.parent.public = []
        self.guild.active_threads.side_effect = OSError("offline")
        found, failed, truncated = await bot._scan_panel_candidates(self.guild, "gate")
        self.assertEqual((found, failed, truncated), ([(10, 1, "marker")], 1, 0))
        interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=4),
                                      response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        await bot.panel_recover_cmd.callback(interaction, "gate")
        self.assertIsNone(interaction.followup.send.await_args.kwargs["view"])
        with self.assertRaises(RuntimeError):
            await bot._approve_panel_candidate(self.guild, "gate", 10, 1, None)
        self.parent.messages = []
        with (patch.object(bot, "_PANEL_NEW_PUBLICATION_ENABLED", True),
              patch.object(panel_publish_store, "reserve") as reserve,
              self.assertRaises(RuntimeError)):
            await bot._publish_new_panel(self.guild, "gate")
        reserve.assert_not_called()
        self.parent.send.assert_not_awaited()
        self.msg.edit.assert_not_awaited()

    async def test_active_thread_limit_stops_approval(self):
        self.guild.active_threads.return_value = [Thread(80, archived=False), Thread(81, archived=False)]
        with patch.object(bot, "_PANEL_SCAN_CHANNEL_LIMIT", 2):
            _, failed, truncated = await bot._scan_panel_candidates(self.guild, "gate")
        self.assertEqual((failed, truncated), (0, 1))
