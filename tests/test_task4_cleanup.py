"""Synthetic tests for the SQLite backup connection lifetime and cleanup closure."""
import importlib  # Deferred until the synthetic DB path is set.
import ast
import atexit
import inspect
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-task4-tests-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "test.db")

bot = importlib.import_module('bot')
backup = importlib.import_module('db.backup')


class Task4CleanupTests(unittest.TestCase):
    def test_backup_closes_both_connections(self):
        source, target = MagicMock(), MagicMock()
        with patch.object(backup.sqlite3, "connect", side_effect=[source, target]):
            bot._sqlite_backup_sync("synthetic-target")
        source.backup.assert_called_once_with(target)
        source.close.assert_called_once_with()
        target.close.assert_called_once_with()

    def test_backup_closes_connections_when_snapshot_fails(self):
        source, target = MagicMock(), MagicMock()
        source.backup.side_effect = RuntimeError("synthetic failure")
        with (patch.object(backup.sqlite3, "connect", side_effect=[source, target]),
              self.assertRaises(RuntimeError)):
            bot._sqlite_backup_sync("synthetic-target")
        source.close.assert_called_once_with()
        target.close.assert_called_once_with()

    def test_invite_cleanup_closure_binds_channel_id(self):
        tree = ast.parse(inspect.getsource(bot._cleanup_public_personal_invite_cards))
        closures = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_inspect"]
        self.assertEqual(len(closures), 1)
        self.assertEqual(closures[0].args.args[-1].arg, "channel_id")
        self.assertIsInstance(closures[0].args.defaults[-1], ast.Name)
        self.assertEqual(closures[0].args.defaults[-1].id, "channel_id")
