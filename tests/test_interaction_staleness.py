"""Regression tests for acknowledging interactions within Discord's response window."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-interaction-tests-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "bot.db")

bot = importlib.import_module('bot')


class InteractionStalenessTests(unittest.TestCase):
    def test_interaction_inside_three_second_window_is_not_discarded(self):
        now = datetime.now(timezone.utc)
        interaction = SimpleNamespace(created_at=now - timedelta(seconds=2.6))

        with patch.object(bot.discord.utils, "utcnow", return_value=now):
            self.assertFalse(bot._stale_click(interaction))

    def test_interaction_after_three_second_window_is_discarded(self):
        now = datetime.now(timezone.utc)
        interaction = SimpleNamespace(created_at=now - timedelta(seconds=3.1))

        with patch.object(bot.discord.utils, "utcnow", return_value=now):
            self.assertTrue(bot._stale_click(interaction))
