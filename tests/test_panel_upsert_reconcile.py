"""Panel reconciliation must adopt exact/stable bot-owned matches, never member messages."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

_test_dir = tempfile.TemporaryDirectory(prefix="cb-panel-upsert-")
atexit.register(_test_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_test_dir.name, "test.db")

bot = importlib.import_module('bot')


class FakeChannel:
    def __init__(self, channel_id, messages=(), error=None):
        self.id = channel_id
        self.messages = list(messages)
        self.error = error
        self.history_limits = []

    async def history(self, *, limit):
        self.history_limits.append(limit)
        if self.error:
            raise self.error
        for message in self.messages[:limit]:
            yield message


def _message(message_id, author_id, *, matches=True, custom_ids=(), title=None):
    children = [SimpleNamespace(custom_id=value) for value in custom_ids]
    return SimpleNamespace(
        id=message_id,
        author=SimpleNamespace(id=author_id),
        attachments=[],
        embeds=[SimpleNamespace(title=title)] if title else [],
        components=[SimpleNamespace(children=children)] if children else [],
        matches=matches,
        delete=AsyncMock(),
    )


def _sender(*, titles=(), component_ids=()):
    async def send(existing=None):
        send.calls.append(existing)
        if existing is not None:
            existing.edited = True
            return existing
        return _message(900, 77)

    send.calls = []
    send._meta = {
        "fingerprint": "panel-v2",
        "img_sha": "",
        "content": "current panel",
        "embed": None,
        "view": None,
        "image_name": None,
        "titles": list(titles),
        "component_ids": list(component_ids),
    }
    send._last_changed = False
    send._cleanup_errors = []
    send._upsert_errors = []
    return send


class PanelUpsertReconcileTests(unittest.IsolatedAsyncioTestCase):
    def _patches(self, cfg, signatures=None):
        stack = ExitStack()
        for patcher in (
            patch.object(bot, "bot", SimpleNamespace(user=SimpleNamespace(id=77))),
            patch.object(bot, "get_cfg", return_value=cfg),
            # [إصلاح البند 1] الكتابات أصبحت عبر cfg_update الذرية: نحاكيها هنا
            # بتطبيق الدالة على قاموس الإعدادات المحلي نفسه.
            patch.object(bot, "cfg_update", side_effect=lambda gid, fn: fn(cfg)),
            patch.object(bot, "save_cfg"),
            patch.object(bot, "_message_matches_panel", side_effect=lambda msg, *_: msg.matches),
            patch.object(bot, "_panel_audit_signatures", return_value=signatures or {"gate": (set(), "")}),
        ):
            stack.enter_context(patcher)
        return stack

    async def test_untracked_exact_bot_panel_requires_approval(self):
        existing = _message(31, 77)
        channel = FakeChannel(21, [existing])
        cfg = {"panels": {}}
        sender = _sender()

        with self._patches(cfg), self.assertRaisesRegex(RuntimeError, "اعتماد"):
            await bot.upsert_panel(SimpleNamespace(id=12), channel, "gate", sender, allow_create=True)

        self.assertEqual(sender.calls, [])
        self.assertEqual(cfg["panels"], {})
        existing.delete.assert_not_awaited()
        self.assertEqual(channel.history_limits, [101])

    async def test_stale_bot_panel_requires_approval(self):
        existing = _message(31, 77, matches=False,
                            custom_ids=("gate:verify",), title="Verification")
        channel = FakeChannel(21, [existing])
        cfg = {"panels": {}}
        sender = _sender(titles=("Verification",), component_ids=("gate:verify",))
        signatures = {"gate": ({"gate:verify"}, "verification")}

        with self._patches(cfg, signatures), self.assertRaisesRegex(RuntimeError, "اعتماد"):
            await bot.upsert_panel(SimpleNamespace(id=12), channel, "gate", sender, allow_create=True)

        self.assertEqual(sender.calls, [])
        self.assertEqual(cfg["panels"], {})
        existing.delete.assert_not_awaited()

    async def test_duplicate_exact_bot_panels_are_not_deleted(self):
        primary = _message(31, 77)
        duplicate = _message(30, 77)
        member_message = _message(29, 88)
        channel = FakeChannel(21, [primary, duplicate, member_message])
        cfg = {"panels": {}}
        sender = _sender()

        with self._patches(cfg), self.assertRaisesRegex(RuntimeError, "اعتماد"):
            await bot.upsert_panel(SimpleNamespace(id=12), channel, "gate", sender, allow_create=True)

        self.assertEqual(sender.calls, [])
        self.assertEqual(cfg["panels"], {})
        primary.delete.assert_not_awaited()
        duplicate.delete.assert_not_awaited()
        member_message.delete.assert_not_awaited()

    async def test_member_message_with_matching_content_is_never_adopted_or_changed(self):
        member_message = _message(29, 88)
        channel = FakeChannel(21, [member_message])
        cfg = {"panels": {}}
        sender = _sender()

        with self._patches(cfg):
            await bot.upsert_panel(SimpleNamespace(id=12), channel, "gate", sender, allow_create=True)

        self.assertEqual(sender.calls, [None])
        self.assertEqual(cfg["panels"]["gate"]["msg"], 900)
        member_message.delete.assert_not_awaited()

    async def test_safe_reconcile_does_not_create_when_no_bot_panel_exists(self):
        channel = FakeChannel(21)
        cfg = {"panels": {}}
        sender = _sender()

        with self._patches(cfg), self.assertRaises(RuntimeError):
            await bot.upsert_panel(
                SimpleNamespace(id=12), channel, "gate", sender, allow_create=False)

        self.assertEqual(sender.calls, [])
        self.assertEqual(cfg["panels"], {})

    async def test_inaccessible_history_fails_closed_without_sending_a_copy(self):
        channel = FakeChannel(21, error=OSError("history unavailable"))
        cfg = {"panels": {}}
        sender = _sender()

        with self._patches(cfg), self.assertRaises(RuntimeError):
            await bot.upsert_panel(SimpleNamespace(id=12), channel, "gate", sender, allow_create=True)

        self.assertEqual(sender.calls, [])
        self.assertEqual(cfg["panels"], {})


class PanelBootSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_reconciles_tracked_panels_without_running_delta_migrations(self):
        guild = SimpleNamespace(id=313)
        fake_bot = SimpleNamespace(
            user=SimpleNamespace(name="test bot"), guilds=[guild], application_id=123)
        panels = AsyncMock(return_value=({"changed": 0, "unchanged": 0,
                                          "duplicates_cleaned": 0}, []))
        sticky = AsyncMock(return_value=(0, 0, []))
        delta = AsyncMock()
        recovery = SimpleNamespace(mark_ready=Mock(), _BASE_DIR="/tmp/test-recovery")

        with (patch.object(bot, "bot", fake_bot),
              patch.object(bot, "_read_saved_sha", return_value=""),
              patch.object(bot, "_db", SimpleNamespace(execute=lambda *_: [])),
              patch.object(bot.C, "STRICT_GUILD_LOCK", False),
              patch.object(bot.C, "GUILD_ID", 1),
              patch.object(bot, "_enforce_guild_lock", new=AsyncMock(return_value=True)),
              patch.object(bot, "_bootstrap_trusted_staff_roles", return_value=[]),
              patch.object(bot, "_STAFF_AUTH_RECONCILED", {guild.id}),
              patch.object(bot, "_BOOT_RECONCILED", set()),
              patch.object(bot, "_refresh_invites", new=AsyncMock()),
              patch.object(bot, "refresh_streamer_select", new=AsyncMock()),
              patch.object(bot, "smart_reconcile", new=AsyncMock()),
              patch.object(bot, "game_rooms_reconcile", new=AsyncMock()),
              patch.object(bot, "run_panels_diff_update", new=panels),
              patch.object(bot.F, "refresh_sticky_guides_diff", new=sticky),
              patch.object(bot, "run_delta_update", new=delta),
              patch.object(bot, "_schedule_presence_update") as schedule_presence,
              patch.object(bot, "update_recovery", recovery),
              patch.object(bot, "_notify_updater_rollback", new=AsyncMock())):
            await bot.on_ready()

        panels.assert_awaited_once_with(guild, only_tracked=True)
        sticky.assert_awaited_once_with(guild)
        delta.assert_not_awaited()
        schedule_presence.assert_called_once_with()
