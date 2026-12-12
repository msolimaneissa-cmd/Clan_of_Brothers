"""Mocked health command: no Discord or real database connections."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_tmp = tempfile.TemporaryDirectory(prefix='cb-health-command-')
atexit.register(_tmp.cleanup)
os.environ['DB_FILE'] = os.path.join(_tmp.name, 'synthetic.sqlite')

bot = importlib.import_module('bot')


class HealthCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_uses_actual_cgroup_and_labels_disabled_tasks(self):
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), response=SimpleNamespace(defer=AsyncMock()),
                                      followup=SimpleNamespace(send=AsyncMock()))
        database = MagicMock()
        database.execute.return_value.fetchone.return_value = (4,)
        loop = SimpleNamespace(is_running=lambda: True)
        stopped = SimpleNamespace(is_running=lambda: False)
        names = ('lockdown_watchdog', 'voice_xp_task', 'stream_watch_task', 'stats_task',
                 'auto_slow_task', 'mvp_spotlight_task', 'memory_janitor_task', 'presence_rotator_task')
        inactive = ('temp_voice_cleanup', 'smart_room_cleanup', 'game_room_cleanup', 'auto_update_task',
                    'daily_backup', 'purge_expired_task')
        patches = [patch.object(bot, name, loop) for name in names]
        patches += [patch.object(bot, name, stopped) for name in inactive]
        from contextlib import ExitStack
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            stack.enter_context(patch.object(bot.F, 'session_scheduler_task', loop))
            stack.enter_context(patch.object(bot, 'bot', SimpleNamespace(latency=0.05)))
            stack.enter_context(patch.object(bot, '_db', database))
            stack.enter_context(patch.object(bot, '_read_rss_mb', return_value=50.0))
            stack.enter_context(patch.object(bot, '_read_saved_sha', return_value=''))
            stack.enter_context(patch.object(bot.runtime_health, 'cgroup_memory', return_value=(104857600, 268435456)))
            stack.enter_context(patch.object(bot, '_AUTO_UPDATER_ENABLED', False))
            stack.enter_context(patch.object(bot.C, 'BACKUP_ENABLED', False))
            stack.enter_context(patch.object(bot.C, 'PURGE_EXPIRED_ENABLED', False))
            stack.enter_context(patch.object(bot, '_AUTO_ROOM_CLEANUP_ENABLED', False))
            stack.enter_context(patch.object(bot, '_LEGACY_PLAINTEXT_BACKUP_ENABLED', False))
            await bot.health_cmd.callback(interaction)
        embed = interaction.followup.send.await_args.kwargs['embed']
        memory = next(field.value for field in embed.fields if field.name.startswith('💾'))
        tasks = next(field.value for field in embed.fields if field.name.startswith('⚙️'))
        self.assertIn('100.0 / 256.0 MiB', memory)
        self.assertIn('50.0 MiB', memory)
        self.assertIn('🟡 `TempVoice`', tasks)
        self.assertIn('🟡 `AutoUpdate`', tasks)
        self.assertIn('🟡 `PurgeExpired`', tasks)
        self.assertNotIn('🔴', tasks)
        self.assertTrue(interaction.followup.send.await_args.kwargs['ephemeral'])

    def test_missing_proc_rss_is_unknown_not_peak_memory(self):
        with patch('builtins.open', side_effect=OSError('unavailable')):
            self.assertEqual(bot._read_rss_mb(), 0.0)

    async def test_cache_maintenance_failure_is_logged_without_stopping_task(self):
        with (patch.object(bot, 'prune_memory_caches', side_effect=RuntimeError('synthetic')),
              patch.object(bot.log, 'exception') as log):
            await bot.memory_janitor_task.coro()
        log.assert_called_once_with('Memory cache maintenance failed')
