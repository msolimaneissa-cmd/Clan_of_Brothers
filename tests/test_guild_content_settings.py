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

    def test_news_and_offers_destinations_are_independent_always_disabled(self):
        settings.configure_disabled(self.path, 1, 'gamerpower', 2)
        settings.configure_disabled(self.path, 1, 'steamnews-cs2', 3)
        settings.configure_disabled(self.path, 2, 'steamnews-cs2', 4)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE guild_content_settings SET enabled=1 WHERE guild_id=1 AND source='steamnews-cs2'")
        settings.configure_disabled(self.path, 1, 'steamnews-cs2', None)
        self.assertEqual(settings.read(self.path, 1, 'steamnews-cs2'), (None, 0))
        self.assertEqual(settings.read(self.path, 1, 'gamerpower'), (2, 0))
        self.assertEqual(settings.read(self.path, 2, 'steamnews-cs2'), (4, 0))

    def test_missing_database_is_not_created_for_news(self):
        path = os.path.join(self.tmp.name, 'missing.db')
        with self.assertRaises(sqlite3.OperationalError):
            settings.configure_disabled(path, 1, 'steamnews-cs2', 3)
        self.assertFalse(os.path.exists(path))

    def test_corrupt_or_duplicate_rows_fail_closed(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('DROP TABLE guild_content_settings')
            conn.execute('CREATE TABLE guild_content_settings (guild_id INTEGER, source TEXT, channel_id, enabled)')
            conn.execute("INSERT INTO guild_content_settings VALUES (1,'gamerpower',-5,0)")
        with self.assertRaises(ValueError):
            settings.read(self.path, 1, 'gamerpower')
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE guild_content_settings SET channel_id=5, enabled='1'")
        with self.assertRaises(ValueError):
            settings.read(self.path, 1, 'gamerpower')
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE guild_content_settings SET enabled=0')
            conn.execute("INSERT INTO guild_content_settings VALUES (1,'gamerpower',5,0)")
        with self.assertRaises(ValueError):
            settings.read(self.path, 1, 'gamerpower')
