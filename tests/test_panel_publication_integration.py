"""End-to-end bot and ledger simulations on an isolated synthetic SQLite file."""
import importlib  # Deferred until the synthetic DB path is set.
import asyncio
import atexit
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-publish-integration-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "import-test.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')
panel_publish_store = importlib.import_module('panel_publish_store')


class PanelPublicationIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="cb-publish-synthetic-")
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "test.db")
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE guild_cfg (guild_id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("INSERT INTO guild_cfg VALUES (?,?)", (1, json.dumps({"panels": {}})))
            db.executescript(Path("migrations/phase1_panel_publish_attempts.sql").read_text(encoding="utf-8"))
        self.channel = SimpleNamespace(id=2, send=AsyncMock(), fetch_message=AsyncMock())
        self.guild = SimpleNamespace(id=1, text_channels=[self.channel], threads=[])
        self.item = SimpleNamespace(id=3, author=SimpleNamespace(id=4), components=[],
                                    embeds=[], edit=AsyncMock(), delete=AsyncMock())
        self.patches = [patch.object(bot.C, "DB_FILE", self.path),
                        patch.object(bot, "_PANEL_NEW_PUBLICATION_ENABLED", True),
                        patch.object(bot, "_panel_recovery_target", return_value=self.channel),
                        patch.object(bot, "get_cfg", side_effect=self.cfg),
                        patch.object(bot, "_scan_panel_candidates", new=AsyncMock(return_value=([], 0, 0)))]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def cfg(self, _guild):
        with sqlite3.connect(self.path) as db:
            return json.loads(db.execute("SELECT data FROM guild_cfg WHERE guild_id=1").fetchone()[0])

    def status(self):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT status FROM panel_publish_attempts WHERE guild_id=1 "
                              "AND panel_key='gate'").fetchone()[0]

    async def test_publish_reserves_then_releases_db_lock_before_network(self):
        self.assertIs(bot._publish_new_panel, bot._panels_subsystem.components._publish_new_panel)
        async def send(_old):
            self.assertEqual(self.status(), "pending")
            def other_writer():
                with sqlite3.connect(self.path, timeout=1) as db:
                    db.execute("CREATE TABLE independent_writer (value INTEGER)")
            await asyncio.to_thread(other_writer)
            return self.item
        sender = AsyncMock(side_effect=send)
        with patch.object(bot, "_prepare_new_panel", new=AsyncMock(return_value=sender)):
            await bot._publish_new_panel(self.guild, "gate")
        self.assertEqual(self.status(), "recorded")
        self.assertEqual(self.cfg(1)["panels"]["gate"]["msg"], 3)
        sender.assert_awaited_once_with(None)

    async def test_unknown_result_remains_pending_and_blocks_next_attempt(self):
        sender = AsyncMock(side_effect=OSError("disconnected"))
        with patch.object(bot, "_prepare_new_panel", new=AsyncMock(return_value=sender)):
            for exception in (OSError, sqlite3.IntegrityError):
                with self.assertRaises(exception):
                    await bot._publish_new_panel(self.guild, "gate")
        self.assertEqual(self.status(), "pending")
        self.assertEqual(sender.await_count, 1)

    async def test_approval_uses_atomic_store_and_refuses_pending_send(self):
        await asyncio.to_thread(panel_publish_store.reserve, self.path, 1, "gate", 2, None, "a" * 32)
        marker_embed = discord.Embed(title="Gate")
        bot._mark_panel_embed(marker_embed, "gate")
        self.item.embeds = [marker_embed]
        self.channel.fetch_message = AsyncMock(return_value=self.item)
        signatures = {"gate": ({"gate:id"}, "gate")}
        with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=4))),
              patch.object(bot, "_scan_panel_candidates", new=AsyncMock(return_value=([(2, 3, "marker")], 0, 0))),
              patch.object(bot, "_panel_audit_signatures", return_value=signatures),
              self.assertRaises(RuntimeError)):
            await bot._approve_panel_candidate(self.guild, "gate", 2, 3, None)
        self.assertEqual(self.status(), "pending")
        self.assertEqual(self.cfg(1), {"panels": {}})
        self.item.edit.assert_not_awaited()
        self.item.delete.assert_not_awaited()

    async def test_approval_success_is_stored_atomically_in_ledger(self):
        marker_embed = discord.Embed(title="Gate")
        bot._mark_panel_embed(marker_embed, "gate")
        self.item.embeds = [marker_embed]
        self.channel.fetch_message = AsyncMock(return_value=self.item)
        with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=4))),
              patch.object(bot, "_scan_panel_candidates", new=AsyncMock(return_value=([(2, 3, "marker")], 0, 0))),
              patch.object(bot, "_panel_audit_signatures", return_value={"gate": ({"gate:id"}, "gate")})):
            await bot._approve_panel_candidate(self.guild, "gate", 2, 3, None)
        self.assertEqual(self.status(), "adopted")
        self.assertEqual(self.cfg(1)["panels"]["gate"]["msg"], 3)
        self.item.edit.assert_not_awaited()
        self.item.delete.assert_not_awaited()

    async def test_recovery_preview_does_not_offer_approval_for_pending_send(self):
        await asyncio.to_thread(panel_publish_store.reserve, self.path, 1, "gate", 2, None, "a" * 32)
        response = SimpleNamespace(defer=AsyncMock())
        followup = SimpleNamespace(send=AsyncMock())
        interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=4),
                                      response=response, followup=followup)
        with patch.object(bot, "_scan_panel_candidates", new=AsyncMock(return_value=([(2, 3, "marker")], 0, 0))):
            await bot.panel_recover_cmd.callback(interaction, "gate")
        self.assertIsNone(followup.send.await_args.kwargs["view"])
        self.assertIn("معلّقة", followup.send.await_args.args[0])

    async def test_reference_changes_during_send_leave_reservation_pending(self):
        async def send(_old):
            def change_reference():
                with sqlite3.connect(self.path) as db:
                    db.execute("UPDATE guild_cfg SET data=? WHERE guild_id=1",
                               (json.dumps({"panels": {"gate": {"ch": 2, "msg": 9}}}),))
            await asyncio.to_thread(change_reference)
            return self.item
        sender = AsyncMock(side_effect=send)
        with (patch.object(bot, "_prepare_new_panel", new=AsyncMock(return_value=sender)),
              self.assertRaises(RuntimeError)):
            await bot._publish_new_panel(self.guild, "gate")
        self.assertEqual(self.status(), "pending")
        self.assertEqual(self.cfg(1)["panels"]["gate"]["msg"], 9)
        sender.assert_awaited_once_with(None)

    async def test_enabled_publish_fails_closed_when_migration_missing(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE panel_publish_attempts")
        sender = AsyncMock(return_value=self.item)
        with (patch.object(bot, "_prepare_new_panel", new=AsyncMock(return_value=sender)),
              self.assertRaises(sqlite3.OperationalError)):
            await bot._publish_new_panel(self.guild, "gate")
        sender.assert_not_awaited()
        self.assertEqual(self.cfg(1), {"panels": {}})

    async def test_uncertain_send_can_be_reconciled_after_explicit_approval_without_resending(self):
        async def send(**kwargs):
            self.item.embeds = [kwargs["embed"].copy()]
            bot.C.bidi_fix_embed(self.item.embeds[0])
            raise OSError("response lost after message was accepted")
        self.channel.send = AsyncMock(side_effect=send)
        async def prepare(_guild, key, channel, marker):
            return await bot._panel_sender(channel, discord.Embed(title="Gate"), None,
                                           panel_key=key, attempt_marker=marker)
        with (patch.object(bot, "_prepare_new_panel", new=prepare), self.assertRaises(RuntimeError)):
            await bot._publish_new_panel(self.guild, "gate")
        self.assertEqual(self.status(), "pending")
        self.assertEqual(self.channel.send.await_count, 1)
        self.channel.fetch_message = AsyncMock(return_value=self.item)
        with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=4))),
              patch.object(bot, "_panel_audit_signatures", return_value={"gate": ({"gate:id"}, "gate")}),
              patch.object(bot, "_scan_panel_candidates", new=AsyncMock(return_value=([(2, 3, "marker")], 0, 0)))):
            response, followup = SimpleNamespace(defer=AsyncMock()), SimpleNamespace(send=AsyncMock())
            interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=4),
                                          response=response, followup=followup)
            await bot.panel_recover_cmd.callback(interaction, "gate")
            view = followup.send.await_args.kwargs["view"]
            self.assertIsInstance(view, bot.PanelRecoveryConfirmView)
            self.assertEqual(self.status(), "pending")
            confirm = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=4),
                                      response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
            with (patch.object(bot.discord, "Member", SimpleNamespace),
                  patch.object(bot, "staff_level", return_value=4)):
                await view.approve.callback(confirm)
            self.assertIn("تسجيل المرجع", confirm.followup.send.await_args.args[0])
        self.assertEqual(self.status(), "recorded")
        self.assertEqual(self.cfg(1)["panels"]["gate"]["msg"], 3)
        self.assertEqual(self.channel.send.await_count, 1)
        self.item.edit.assert_not_awaited()
        self.item.delete.assert_not_awaited()

    async def test_pending_cannot_be_reconciled_with_wrong_or_missing_marker(self):
        await asyncio.to_thread(panel_publish_store.reserve, self.path, 1, "gate", 2, None, "a" * 32)
        embed = discord.Embed(title="Gate")
        bot._apply_panel_marker(embed, "gate", "b" * 32)
        self.item.embeds = [embed]
        self.channel.fetch_message = AsyncMock(return_value=self.item)
        with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=4))),
              patch.object(bot, "_panel_audit_signatures", return_value={"gate": ({"gate:id"}, "gate")}),
              patch.object(bot, "_scan_panel_candidates", new=AsyncMock(return_value=([(2, 3, "marker")], 0, 0)))):
            response, followup = SimpleNamespace(defer=AsyncMock()), SimpleNamespace(send=AsyncMock())
            interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=4),
                                          response=response, followup=followup)
            await bot.panel_recover_cmd.callback(interaction, "gate")
            self.assertIsNone(followup.send.await_args.kwargs["view"])
            with self.assertRaises(RuntimeError):
                await bot._approve_panel_candidate(self.guild, "gate", 2, 3, None, "a" * 32)
        self.assertEqual(self.status(), "pending")
        self.assertEqual(self.cfg(1), {"panels": {}})

    async def test_reconciliation_stops_when_scan_incomplete_or_ambiguous(self):
        await asyncio.to_thread(panel_publish_store.reserve, self.path, 1, "gate", 2, None, "a" * 32)
        embed = discord.Embed(title="Gate")
        bot._apply_panel_marker(embed, "gate", "a" * 32)
        self.item.embeds = [embed]
        self.channel.fetch_message = AsyncMock(return_value=self.item)
        scans = [([(2, 3, "marker")], 1, 0), ([(2, 3, "marker")], 0, 1),
                 ([(2, 3, "marker"), (2, 5, "marker")], 0, 0), ([], 0, 0)]
        with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=4))),
              patch.object(bot, "_panel_audit_signatures", return_value={"gate": ({"gate:id"}, "gate")})):
            for scan in scans:
                response, followup = SimpleNamespace(defer=AsyncMock()), SimpleNamespace(send=AsyncMock())
                interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=4),
                                              response=response, followup=followup)
                with patch.object(bot, "_scan_panel_candidates", new=AsyncMock(return_value=scan)):
                    await bot.panel_recover_cmd.callback(interaction, "gate")
                    self.assertIsNone(followup.send.await_args.kwargs["view"])
                    with self.assertRaises(RuntimeError):
                        await bot._approve_panel_candidate(self.guild, "gate", 2, 3, None, "a" * 32)
        self.assertEqual(self.status(), "pending")
        self.assertEqual(self.cfg(1), {"panels": {}})

    async def test_changed_candidate_between_preview_and_confirmation_is_not_adopted(self):
        await asyncio.to_thread(panel_publish_store.reserve, self.path, 1, "gate", 2, None, "a" * 32)
        embed = discord.Embed(title="Gate")
        bot._apply_panel_marker(embed, "gate", "a" * 32)
        self.item.embeds = [embed]
        self.channel.fetch_message = AsyncMock(return_value=self.item)
        response, followup = SimpleNamespace(defer=AsyncMock()), SimpleNamespace(send=AsyncMock())
        interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=4),
                                      response=response, followup=followup)
        with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=4))),
              patch.object(bot, "_panel_audit_signatures", return_value={"gate": ({"gate:id"}, "gate")}),
              patch.object(bot, "_scan_panel_candidates", new=AsyncMock(return_value=([(2, 3, "marker")], 0, 0)))):
            await bot.panel_recover_cmd.callback(interaction, "gate")
            view = followup.send.await_args.kwargs["view"]
            self.assertIsNotNone(view)
            bot._apply_panel_marker(self.item.embeds[0], "gate", "b" * 32)
            with self.assertRaises(RuntimeError):
                await bot._approve_panel_candidate(self.guild, "gate", 2, 3, None, view.attempt_marker)
        self.assertEqual(self.status(), "pending")
        self.assertEqual(self.cfg(1), {"panels": {}})

    async def test_pending_candidate_owned_by_member_cannot_be_reconciled(self):
        await asyncio.to_thread(panel_publish_store.reserve, self.path, 1, "gate", 2, None, "a" * 32)
        embed = discord.Embed(title="Gate")
        bot._apply_panel_marker(embed, "gate", "a" * 32)
        self.item.embeds = [embed]
        self.item.author.id = 5
        self.channel.fetch_message = AsyncMock(return_value=self.item)
        response, followup = SimpleNamespace(defer=AsyncMock()), SimpleNamespace(send=AsyncMock())
        interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=4),
                                      response=response, followup=followup)
        with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=4))),
              patch.object(bot, "_panel_audit_signatures", return_value={"gate": ({"gate:id"}, "gate")}),
              patch.object(bot, "_scan_panel_candidates", new=AsyncMock(return_value=([(2, 3, "marker")], 0, 0)))):
            await bot.panel_recover_cmd.callback(interaction, "gate")
            self.assertIsNone(followup.send.await_args.kwargs["view"])
            with self.assertRaises(RuntimeError):
                await bot._approve_panel_candidate(self.guild, "gate", 2, 3, None, "a" * 32)
        self.assertEqual(self.status(), "pending")
        self.assertEqual(self.cfg(1), {"panels": {}})

    async def test_role_candidate_in_other_channel_is_recorded_with_its_channel(self):
        other = SimpleNamespace(id=9, fetch_message=AsyncMock(return_value=self.item), send=AsyncMock())
        self.guild.text_channels = [self.channel, other]
        embed = discord.Embed(title="Old roles")
        bot._apply_panel_marker(embed, "roles_ranks")
        self.item.embeds = [embed]
        signatures = {"roles_ranks": ({"role:id"}, "old roles")}
        with (patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=4))),
              patch.object(bot, "_panel_audit_signatures", return_value=signatures),
              patch.object(bot, "_scan_panel_candidates", new=AsyncMock(return_value=([(9, 3, "marker")], 0, 0)))):
            await bot._approve_panel_candidate(self.guild, "roles_ranks", 9, 3, None)
        panels = self.cfg(1)["panels"]
        self.assertEqual(panels["roles_multi"], [0, 3])
        self.assertEqual(panels["roles_multi_channels"], [0, 9])
        self.item.edit.assert_not_awaited()
        self.item.delete.assert_not_awaited()
        other.send.assert_not_awaited()
