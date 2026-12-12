"""Recovery requires a complete scan, explicit approval and revalidation."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import copy
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-panel-recovery-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

sqlite3 = importlib.import_module('sqlite3')

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')
panel_publish_store = importlib.import_module('panel_publish_store')


def message(mid=50, author=1, component="gate:verify", title="Gate"):
    return SimpleNamespace(id=mid, author=SimpleNamespace(id=author),
                           components=[SimpleNamespace(children=[SimpleNamespace(custom_id=component)])],
                           embeds=[SimpleNamespace(title=title)], edit=AsyncMock(), delete=AsyncMock())


class Channel:
    def __init__(self, cid=10, messages=(), error=False):
        self.id, self.messages, self.error = cid, list(messages), error
        self.send = AsyncMock()
        self.fetch_message = AsyncMock(side_effect=self.fetch)

    async def fetch(self, mid):
        for item in self.messages:
            if item.id == mid:
                return item
        raise discord.NotFound(SimpleNamespace(status=404, reason="missing"), "missing")

    async def archived_threads(self, *, private=False, limit=100):
        if False:
            yield None

    async def history(self, *, limit):
        if self.error:
            raise OSError("unavailable")
        for item in self.messages[:limit]:
            yield item


class PanelRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.item = message()
        self.channel = Channel(messages=[self.item])
        self.cfg = {"panels": {}}
        self.guild = SimpleNamespace(id=11, text_channels=[self.channel], threads=[],
                                     get_channel_or_thread=lambda cid: self.channel if cid == 10 else None)
        self.guild.active_threads = AsyncMock(return_value=[])
        self.patches = [patch.object(bot, "_PANEL_NEW_PUBLICATION_ENABLED", False),
                        patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=1))),
                        patch.object(bot, "_panel_audit_signatures", return_value={"gate": ({"gate:verify"}, "gate")}),
                        patch.object(bot, "_panel_recovery_target", return_value=self.channel),
                        patch.object(bot, "get_cfg", side_effect=lambda _id: copy.deepcopy(self.cfg)),
                        patch.object(bot, "save_cfg", side_effect=self.save),
                        patch.object(panel_publish_store, "reserve", side_effect=self.reserve),
                        patch.object(panel_publish_store, "record_sent", side_effect=self.record_sent),
                        patch.object(panel_publish_store, "adopt", side_effect=self.adopt),
                        patch.object(panel_publish_store, "adopt_without_ledger", side_effect=self.adopt_legacy)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.saves = 0

    def save(self, _guild, cfg):
        self.saves += 1
        self.cfg = copy.deepcopy(cfg)

    def adopt(self, _path, guild_id, key, channel_id, message_id, expected_ref):
        raise sqlite3.OperationalError("no such table: panel_publish_attempts")

    def adopt_legacy(self, _path, guild_id, key, channel_id, message_id, expected_ref):
        cfg = bot.get_cfg(guild_id)
        if key in cfg.get("panel_publish_pending", {}):
            raise RuntimeError("Legacy send outcome needs manual review")
        panels = cfg.setdefault("panels", {})
        if bot._panel_recovery_reference(panels, key) != expected_ref:
            raise RuntimeError("Panel reference changed")
        panel_publish_store._store_ref(cfg, key, channel_id, message_id)
        bot.save_cfg(guild_id, cfg)

    def reserve(self, _path, guild_id, key, channel_id, expected_ref, attempt_marker):
        cfg = bot.get_cfg(guild_id)
        pending = cfg.setdefault("panel_publish_pending", {})
        if key in pending:
            raise RuntimeError("Unresolved previous send")
        pending[key] = {"ch": channel_id}
        bot.save_cfg(guild_id, cfg)

    def record_sent(self, _path, guild_id, key, channel_id, message_id, expected_ref, attempt_marker):
        cfg = bot.get_cfg(guild_id)
        cfg["panels"][key] = {"ch": channel_id, "msg": message_id, "hash": "", "img_sha": ""}
        del cfg["panel_publish_pending"][key]
        bot.save_cfg(guild_id, cfg)

    async def test_preview_only_and_confirm_registers_without_message_edits(self):
        found, failed, truncated = await bot._scan_panel_candidates(self.guild, "gate")
        self.assertEqual((found, failed, truncated), ([(10, 50, "legacy")], 0, 0))
        self.assertEqual(self.saves, 0)
        await bot._approve_panel_candidate(self.guild, "gate", 10, 50, None)
        self.assertEqual(self.cfg["panels"]["gate"]["msg"], 50)
        self.assertEqual(self.saves, 1)
        self.item.edit.assert_not_awaited()
        self.item.delete.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_duplicate_in_different_channel_prevents_approval(self):
        self.guild.text_channels.append(Channel(12, [message(51)]))
        with self.assertRaisesRegex(RuntimeError, "ملتبس"):
            await bot._approve_panel_candidate(self.guild, "gate", 10, 50, None)
        self.assertEqual(self.saves, 0)

    async def test_unavailable_and_truncated_history_prevent_approval(self):
        for other in (Channel(12, error=True), Channel(12, [message(i, author=2) for i in range(4)])):
            self.guild.text_channels = [self.channel, other]
            with patch.object(bot, "_PANEL_AUDIT_LIMIT", 3), self.assertRaises(RuntimeError):
                await bot._approve_panel_candidate(self.guild, "gate", 10, 50, None)
        self.assertEqual(self.saves, 0)

    async def test_existing_reference_and_changed_reference_are_not_overwritten(self):
        self.cfg = {"panels": {"gate": {"ch": 10, "msg": 50}}}
        with self.assertRaises(RuntimeError):
            await bot._approve_panel_candidate(self.guild, "gate", 10, 50, (10, 50))
        with self.assertRaises(RuntimeError):
            await bot._approve_panel_candidate(self.guild, "gate", 10, 50, None)
        self.assertEqual(self.saves, 0)

    async def test_missing_reference_can_be_replaced_after_approval(self):
        self.cfg = {"panels": {"gate": {"ch": 10, "msg": 99}}}
        await bot._approve_panel_candidate(self.guild, "gate", 10, 50, (10, 99))
        self.assertEqual(self.cfg["panels"]["gate"]["msg"], 50)

    async def test_candidate_change_or_another_key_reference_is_rejected(self):
        self.item.author.id = 2
        with self.assertRaises(RuntimeError):
            await bot._approve_panel_candidate(self.guild, "gate", 10, 50, None)
        self.item.author.id = 1
        self.cfg = {"panels": {"rules": {"ch": 10, "msg": 50}}}
        with self.assertRaises(RuntimeError):
            await bot._approve_panel_candidate(self.guild, "gate", 10, 50, None)
        self.assertEqual(self.saves, 0)

    async def test_confirmation_checks_authorization_at_click(self):
        view = bot.PanelRecoveryConfirmView(11, 22, "gate", 10, 50, None)
        interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=22),
                                      response=SimpleNamespace(send_message=AsyncMock()))
        with patch.object(bot, "_approve_panel_candidate", new=AsyncMock()) as approve:
            await view.approve.callback(interaction)
        approve.assert_not_awaited()
        self.assertEqual(self.saves, 0)
        self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])

    async def test_preview_command_presents_link_and_no_write(self):
        response = SimpleNamespace(defer=AsyncMock())
        followup = SimpleNamespace(send=AsyncMock())
        interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=22), response=response, followup=followup)
        await bot.panel_recover_cmd.callback(interaction, "gate")
        result = followup.send.await_args
        self.assertIn("https://discord.com/channels/11/10/50", result.args[0])
        self.assertIsInstance(result.kwargs["view"], bot.PanelRecoveryConfirmView)
        self.assertEqual(self.saves, 0)

    async def test_unknown_send_outcome_remains_pending_and_blocks_retry(self):
        self.enterContext(patch.object(bot, "_PANEL_NEW_PUBLICATION_ENABLED", True))
        self.channel.messages = []
        sender = AsyncMock(side_effect=OSError("connection lost"))
        with patch.object(bot, "_prepare_new_panel", new=AsyncMock(return_value=sender)):
            with self.assertRaises(OSError):
                await bot._publish_new_panel(self.guild, "gate")
            self.assertIn("gate", self.cfg["panel_publish_pending"])
            with self.assertRaises(RuntimeError):
                await bot._publish_new_panel(self.guild, "gate")
        self.assertEqual(sender.await_count, 1)
        self.assertNotIn("gate", self.cfg["panels"])

    async def test_send_succeeded_but_reference_save_failed_leaves_intent(self):
        self.enterContext(patch.object(bot, "_PANEL_NEW_PUBLICATION_ENABLED", True))
        self.channel.messages = []
        sender = AsyncMock(return_value=self.item)
        calls = 0
        def failing_save(guild_id, cfg):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated commit failure")
            self.save(guild_id, cfg)
        with (patch.object(bot, "_prepare_new_panel", new=AsyncMock(return_value=sender)),
              patch.object(bot, "save_cfg", side_effect=failing_save)):
            with self.assertRaises(OSError):
                await bot._publish_new_panel(self.guild, "gate")
            with self.assertRaises(RuntimeError):
                await bot._publish_new_panel(self.guild, "gate")
        self.assertEqual(sender.await_count, 1)
        self.assertIn("gate", self.cfg["panel_publish_pending"])
        self.channel.messages = [self.item]
        with (patch.object(bot, "_PANEL_NEW_PUBLICATION_ENABLED", False),
              self.assertRaises(RuntimeError)):
            await bot._approve_panel_candidate(self.guild, "gate", 10, 50, None)
        self.assertNotIn("gate", self.cfg["panels"])
        self.assertIn("gate", self.cfg["panel_publish_pending"])

    async def test_explicit_new_publication_records_intent_then_reference(self):
        self.enterContext(patch.object(bot, "_PANEL_NEW_PUBLICATION_ENABLED", True))
        self.channel.messages = []
        sender = AsyncMock(return_value=self.item)
        with patch.object(bot, "_prepare_new_panel", new=AsyncMock(return_value=sender)):
            await bot._publish_new_panel(self.guild, "gate")
        self.assertEqual(self.saves, 2)
        self.assertEqual(self.cfg["panels"]["gate"]["msg"], 50)
        self.assertEqual(self.cfg["panel_publish_pending"], {})
        sender.assert_awaited_once_with(None)

    async def test_title_only_candidate_cannot_be_approved(self):
        with patch.object(bot, "_panel_audit_signatures", return_value={"gate": (set(), "gate")}):
            candidates, _, _ = await bot._scan_panel_candidates(self.guild, "gate")
            self.assertEqual(candidates, [(10, 50, "ambiguous")])
            with self.assertRaises(RuntimeError):
                await bot._approve_panel_candidate(self.guild, "gate", 10, 50, None)
        self.assertEqual(self.saves, 0)

    async def test_role_reference_is_registered_in_its_slot(self):
        with patch.object(bot, "_panel_audit_signatures", return_value={
                "roles_ranks": ({"gate:verify"}, "gate")}):
            await bot._approve_panel_candidate(self.guild, "roles_ranks", 10, 50, None)
        self.assertEqual(self.cfg["panels"]["roles_multi"], [0, 50])
        self.assertEqual(self.cfg["panels"]["roles_multi_hashes"], ["", ""])
        self.item.edit.assert_not_awaited()
        self.item.delete.assert_not_awaited()

    async def test_publish_confirm_rechecks_authorization(self):
        view = bot.PanelPublishConfirmView(11, 22, "gate")
        interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=22),
                                      response=SimpleNamespace(send_message=AsyncMock()))
        with patch.object(bot, "_publish_new_panel", new=AsyncMock()) as publish:
            await view.publish.callback(interaction)
        publish.assert_not_awaited()
        self.assertEqual(self.saves, 0)

    async def test_publish_refuses_any_candidate(self):
        self.enterContext(patch.object(bot, "_PANEL_NEW_PUBLICATION_ENABLED", True))
        with (patch.object(bot, "_prepare_new_panel", new=AsyncMock()) as prepare,
              self.assertRaises(RuntimeError)):
            await bot._publish_new_panel(self.guild, "gate")
        prepare.assert_not_awaited()
        self.assertEqual(self.saves, 0)

    async def test_simultaneous_publications_send_at_most_once_in_one_process(self):
        self.enterContext(patch.object(bot, "_PANEL_NEW_PUBLICATION_ENABLED", True))
        import asyncio
        self.channel.messages = []
        entered, release = asyncio.Event(), asyncio.Event()
        async def sender(_message):
            entered.set()
            await release.wait()
            return self.item
        with patch.object(bot, "_prepare_new_panel", new=AsyncMock(return_value=sender)):
            first = asyncio.create_task(bot._publish_new_panel(self.guild, "gate"))
            await asyncio.wait_for(entered.wait(), 1)
            second = asyncio.create_task(bot._publish_new_panel(self.guild, "gate"))
            release.set()
            await first
            with self.assertRaises(RuntimeError):
                await second
        self.assertEqual(self.saves, 2)
        self.assertEqual(self.cfg["panels"]["gate"]["msg"], 50)

    async def test_marker_identifies_renamed_panel_without_components(self):
        embed = discord.Embed(title="Old title")
        bot._mark_panel_embed(embed, "gate")
        self.item.embeds = [embed]
        self.item.components = []
        candidates, failed, truncated = await bot._scan_panel_candidates(self.guild, "gate")
        self.assertEqual((candidates, failed, truncated), ([(10, 50, "marker")], 0, 0))
        await bot._approve_panel_candidate(self.guild, "gate", 10, 50, None)
        self.assertEqual(self.cfg["panels"]["gate"]["msg"], 50)
        self.item.edit.assert_not_awaited()
        self.item.delete.assert_not_awaited()

    async def test_conflicting_or_duplicate_marker_never_authorizes(self):
        for footer in ("CB-PANEL:v1:rules", "CB-PANEL:v1:gate\nCB-PANEL:v1:gate"):
            embed = discord.Embed(title="Gate")
            embed.set_footer(text=footer)
            self.item.embeds = [embed]
            candidates, _, _ = await bot._scan_panel_candidates(self.guild, "gate")
            self.assertEqual(candidates, [(10, 50, "ambiguous")])
            with self.assertRaises(RuntimeError):
                await bot._approve_panel_candidate(self.guild, "gate", 10, 50, None)
        self.assertEqual(self.saves, 0)

    async def test_marker_conflicting_with_another_strong_identity_blocks_approval(self):
        embed = discord.Embed(title="Other")
        bot._mark_panel_embed(embed, "gate")
        self.item.embeds = [embed]
        self.item.components = [SimpleNamespace(children=[SimpleNamespace(custom_id="other:button")])]
        signatures = {"gate": ({"gate:verify"}, "gate"), "other": ({"other:button"}, "other")}
        with patch.object(bot, "_panel_audit_signatures", return_value=signatures):
            candidates, _, _ = await bot._scan_panel_candidates(self.guild, "gate")
            self.assertEqual(candidates, [(10, 50, "ambiguous")])
            with self.assertRaises(RuntimeError):
                await bot._approve_panel_candidate(self.guild, "gate", 10, 50, None)
        self.assertEqual(self.saves, 0)

    async def test_disabled_publication_refuses_before_scan_or_send(self):
        with (patch.object(bot, "_PANEL_NEW_PUBLICATION_ENABLED", False),
              patch.object(bot, "_scan_panel_candidates", new=AsyncMock()) as scan,
              self.assertRaisesRegex(RuntimeError, "معطّل")):
            await bot._publish_new_panel(self.guild, "gate")
        scan.assert_not_awaited()
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.saves, 0)

    async def test_disabled_publication_command_never_shows_confirmation(self):
        response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        interaction = SimpleNamespace(guild=self.guild, response=response)
        with patch.object(bot, "_PANEL_NEW_PUBLICATION_ENABLED", False):
            await bot.panel_publish_cmd.callback(interaction, "gate")
        response.defer.assert_not_awaited()
        self.assertIn("معطّل", response.send_message.await_args.args[0])
        self.assertTrue(response.send_message.await_args.kwargs["ephemeral"])
