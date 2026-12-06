"""The update status must not run migrations or mutate stored state."""
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-preview-tests-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

import bot
import config as C


class UpdatePreviewTests(unittest.TestCase):
    def test_status_is_read_only_and_warns_about_limits(self):
        migrations = (("pending", "An update", object()),)
        with (patch.object(bot, "_get_applied_updates", return_value={}) as read,
              patch.object(bot, "_ensure_baseline_updates", side_effect=AssertionError("write")),
              patch.object(bot, "_mark_update_applied", side_effect=AssertionError("write")),
              patch.object(bot, "LIVE_UPDATE_MIGRATIONS", migrations)):
            text = C._BIDI_CLEAN_RX.sub("", bot.build_update_status_text(SimpleNamespace(id=17)))
        read.assert_called_once_with(17)
        self.assertIn("pending", text)
        self.assertIn("not a live diff", text)
        self.assertIn("may change or delete resources", text)

    def test_empty_pending_does_not_claim_server_verified(self):
        with (patch.object(bot, "_get_applied_updates", return_value={}),
              patch.object(bot, "LIVE_UPDATE_MIGRATIONS", ())):
            text = C._BIDI_CLEAN_RX.sub("", bot.build_update_status_text(SimpleNamespace(id=17)))
        self.assertIn("لم نتحقق", text)


class DefaultUpdatePreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_update_only_previews_and_never_runs_repair(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=22),
                                      response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()))
        with (patch.object(bot, "_get_applied_updates", return_value={}),
              patch.object(bot, "run_full_setup_repair", new=AsyncMock()) as repair,
              patch.object(bot, "run_panels_diff_update", new=AsyncMock()) as panels,
              patch.object(bot, "run_fixperms", new=AsyncMock()) as perms):
            await bot.update_cmd.callback(interaction)
        repair.assert_not_awaited()
        panels.assert_not_awaited()
        perms.assert_not_awaited()
        interaction.response.defer.assert_not_awaited()
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertFalse(kwargs["allowed_mentions"].everyone)

    async def test_disabled_duplicate_cleanup_never_marks_migration_success(self):
        with (patch.object(bot, "run_panels_diff_update", new=AsyncMock()) as panels,
              self.assertRaisesRegex(RuntimeError, "disabled")):
            await bot._mig_2026_r47_polish_and_deduplicate_panels(SimpleNamespace(id=22))
        panels.assert_not_awaited()
