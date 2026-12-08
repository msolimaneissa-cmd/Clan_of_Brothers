"""Do not create, send, prune, or claim encryption of legacy plaintext backups."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-backup-guard-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

bot = importlib.import_module('bot')


class PlaintextBackupGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_backup_command_does_not_copy_or_write_while_opt_in_is_off(self):
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()))
        with (patch.object(bot.C, "BACKUP_ENABLED", False),
              patch.object(bot, "_create_configured_backup_sync", side_effect=AssertionError("backup write"))):
            await bot.backup_cmd.callback(interaction)
        interaction.response.defer.assert_not_awaited()
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertFalse(kwargs["allowed_mentions"].everyone)

    async def test_daily_backup_performs_no_cleanup_or_copy_while_opt_in_is_off(self):
        with (patch.object(bot.C, "BACKUP_ENABLED", False),
              patch.object(bot.maintenance, "purge_expired", side_effect=AssertionError("purge")),
              patch.object(bot, "_create_configured_backup_sync", side_effect=AssertionError("backup"))):
            await bot.daily_backup.coro()

    async def test_enabled_backup_never_purges_expired_records(self):
        run_in_thread = AsyncMock(return_value="/synthetic/backup.sqlite")
        with (patch.object(bot.C, "BACKUP_ENABLED", True),
              patch.object(bot.asyncio, "to_thread", new=run_in_thread),
              patch.object(bot.os.path, "getsize", return_value=1024),
              patch.object(bot.maintenance, "purge_expired") as purge):
            await bot.daily_backup.coro()
        run_in_thread.assert_awaited_once_with(bot._create_configured_backup_sync)
        purge.assert_not_called()

    async def test_expired_record_purge_requires_its_own_explicit_flag(self):
        run_in_thread = AsyncMock()
        with (patch.object(bot.C, "PURGE_EXPIRED_ENABLED", False),
              patch.object(bot.asyncio, "to_thread", new=run_in_thread)):
            await bot.purge_expired_task.coro()
        run_in_thread.assert_not_awaited()

        now = datetime(2026, 4, 10, tzinfo=timezone.utc)
        cutoff_day = (now - timedelta(days=30)).strftime("%Y-%m-%d")
        with (patch.object(bot.C, "PURGE_EXPIRED_ENABLED", True),
              patch.object(bot.C, "now_cairo", return_value=now),
              patch.object(bot.asyncio, "to_thread", new=run_in_thread)):
            await bot.purge_expired_task.coro()
        run_in_thread.assert_awaited_once_with(
            bot.maintenance.purge_expired, bot.C.DB_FILE, cutoff_day)

    async def test_legacy_helper_cannot_delete_or_write_while_disabled(self):
        with (patch.object(bot.os, "remove", side_effect=AssertionError("delete")),
              self.assertRaisesRegex(RuntimeError, "disabled")):
            bot.db_backup.legacy_snapshot_and_compress(
                "synthetic.db", True, "synthetic-backups", 2, lambda _: None)
