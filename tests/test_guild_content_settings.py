"""Synthetic settings fixtures; no real guild, network or database."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import guild_content_settings as settings


class GuildContentSettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-content-settings-')
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'settings.db')
        sql = Path(__file__).resolve().parents[1] / 'migrations/phase4_content_settings.sql'
        with sqlite3.connect(self.path) as conn:
            conn.executescript(sql.read_text(encoding='utf-8'))

    def test_isolation_and_disabled_default(self):
        self.assertEqual(settings.read(self.path, 1, 'gamerpower'), (None, 0))
        settings.configure_disabled(self.path, 1, 'gamerpower', 2)
        self.assertEqual(settings.read(self.path, 1, 'gamerpower'), (2, 0))
        self.assertEqual(settings.read(self.path, 2, 'gamerpower'), (None, 0))

    def test_unapproved_sources_and_bad_channel_are_rejected(self):
        with self.assertRaises(ValueError):
            settings.configure_disabled(self.path, 1, 'unknown', 2)
        with self.assertRaises(ValueError):
            settings.configure_disabled(self.path, 1, 'gamerpower', True)
