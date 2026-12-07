"""Synthetic isolated draft game preference scenarios."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import content_game_preferences as prefs


class ContentGamePreferencesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-game-preferences-')
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'synthetic.db')
        sql = Path(__file__).resolve().parents[1] / 'migrations/phase5_content_game_preferences.sql'
        with sqlite3.connect(self.path) as conn:
            conn.executescript(sql.read_text(encoding='utf-8'))

    def test_independent_guilds_and_games_can_set_clear_and_read(self):
        self.assertFalse(prefs.read(self.path, 1, 'valorant'))
        prefs.configure(self.path, 1, 'valorant', True)
        prefs.configure(self.path, 2, 'valorant', True)
        prefs.configure(self.path, 1, 'minecraft', True)
        prefs.configure(self.path, 1, 'valorant', False)
        self.assertFalse(prefs.read(self.path, 1, 'valorant'))
        self.assertTrue(prefs.read(self.path, 2, 'valorant'))
        self.assertTrue(prefs.read(self.path, 1, 'minecraft'))

    def test_bad_game_flags_and_missing_database_are_rejected(self):
        for game in ('valorant ', 'VALORANT', 'unknown', 'https://evil.example/'):
            with self.subTest(game=game), self.assertRaises(ValueError):
                prefs.configure(self.path, 1, game, True)
        for selected in (1, 0, 'true', None):
            with self.subTest(selected=selected), self.assertRaises(TypeError):
                prefs.configure(self.path, 1, 'valorant', selected)
        missing = os.path.join(self.tmp.name, 'missing.db')
        with self.assertRaises(sqlite3.OperationalError):
            prefs.configure(missing, 1, 'valorant', True)
        self.assertFalse(os.path.exists(missing))

    def test_write_failure_rolls_back_and_preserves_existing_value(self):
        prefs.configure(self.path, 1, 'valorant', True)
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE TRIGGER deny_update BEFORE UPDATE ON guild_content_game_preferences "
                         "BEGIN SELECT RAISE(ABORT, 'synthetic'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            prefs.configure(self.path, 1, 'valorant', False)
        self.assertTrue(prefs.read(self.path, 1, 'valorant'))

    def test_list_selected_is_guild_filtered_sorted_and_detects_corruption(self):
        prefs.configure(self.path, 1, 'valorant', True)
        prefs.configure(self.path, 1, 'cs2', True)
        prefs.configure(self.path, 1, 'minecraft', False)
        prefs.configure(self.path, 2, 'minecraft', True)
        self.assertEqual(prefs.list_selected(self.path, 1), ['cs2', 'valorant'])
        self.assertEqual(prefs.list_selected(self.path, 2), ['minecraft'])
        with sqlite3.connect(self.path) as conn:
            conn.execute("INSERT INTO guild_content_game_preferences VALUES(1,'invalid-game',1,1)")
        with self.assertRaises(ValueError):
            prefs.list_selected(self.path, 1)
        self.assertEqual(prefs.list_selected(self.path, 2), ['minecraft'])

    def test_ambiguous_or_invalid_legacy_schema_fails_closed(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('DROP TABLE guild_content_game_preferences')
            conn.execute('CREATE TABLE guild_content_game_preferences (guild_id INTEGER, game_id TEXT, selected)')
            conn.execute("INSERT INTO guild_content_game_preferences VALUES (1,'cs2','1')")
        with self.assertRaises(ValueError):
            prefs.read(self.path, 1, 'cs2')
        with self.assertRaises(ValueError):
            prefs.list_selected(self.path, 1)
        with sqlite3.connect(self.path) as conn:
            conn.execute('UPDATE guild_content_game_preferences SET selected=1')
            conn.execute("INSERT INTO guild_content_game_preferences VALUES (1,'cs2',0)")
        with self.assertRaises(ValueError):
            prefs.read(self.path, 1, 'cs2')
        with self.assertRaises(ValueError):
            prefs.list_selected(self.path, 1)
