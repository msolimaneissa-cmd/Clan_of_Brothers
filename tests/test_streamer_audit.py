"""Synthetic streamer snapshots and analysis; no Discord/network access."""
import os
import sqlite3
import tempfile
import unittest

import streamer_audit


class StreamerAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-streamer-audit-')
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'fixture.db')
        with sqlite3.connect(self.path) as conn:
            conn.execute('CREATE TABLE streamers (guild_id INTEGER, user_id INTEGER, category_id INTEGER, platforms TEXT)')
            conn.execute('CREATE TABLE streamer_channels (guild_id INTEGER, user_id INTEGER, platform TEXT, kind TEXT, channel_id INTEGER, active INTEGER)')
            conn.executemany('INSERT INTO streamers VALUES (?, ?, ?, ?)',
                             [(1, 10, 20, '{"youtube":"test"}'), (1, 11, None, '{bad'), (2, 12, 21, '{}')])
            conn.executemany('INSERT INTO streamer_channels VALUES (?, ?, ?, ?, ?, ?)', [
                (1, 10, 'youtube', 'live', 30, 1), (1, 10, 'youtube', 'videos', 30, 1),
                (1, 11, 'youtube', 'live', 31, 1), (2, 12, 'youtube', 'live', 32, 1)])

    def test_snapshot_and_summary_are_bounded_read_only(self):
        creators, channels, truncated = streamer_audit.snapshot(self.path, 1)
        report = streamer_audit.summarize(creators, channels, {20}, {30}, {'youtube'})
        self.assertFalse(truncated)
        self.assertEqual(report['creators'], 2)
        self.assertEqual(report['category_unavailable'], 1)
        self.assertEqual(report['invalid_platforms'], 1)
        self.assertEqual(report['channel_unavailable'], 1)
        self.assertEqual(report['duplicate_channels'], 1)
        self.assertTrue(streamer_audit.snapshot(self.path, 1, creator_limit=1)[2])
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM streamers').fetchone()[0], 3)

    def test_missing_db_is_not_created(self):
        path = os.path.join(self.tmp.name, 'missing.db')
        with self.assertRaises(sqlite3.OperationalError):
            streamer_audit.snapshot(path, 1)
        self.assertFalse(os.path.exists(path))

    def test_invalid_and_ambiguous_platform_data_rejected(self):
        for raw in (None, '', 'null', '[]', '{bad', '{"youtube":"x","youtube":"y"}',
                    '{"unknown":"x"}', '{"youtube":null}', '{"youtube":"  "}', ' '*16385):
            with self.subTest(raw=str(raw)[:80]), self.assertRaises(ValueError):
                streamer_audit.parse_platforms(raw, {'youtube'})
        self.assertEqual(streamer_audit.parse_platforms('{}', {'youtube'}), {})
        self.assertEqual(streamer_audit.parse_platforms('{"youtube":"x"}', {'youtube'}), {'youtube': 'x'})

    def test_expected_channels_parent_and_shared_category_are_counts_only(self):
        creators = [(1, 10, '{"youtube":"secret-handle","twitch":"other"}'),
                    (2, 10, '{"twitch":"hidden"}'), (3, 11, '{bad')]
        channels = [(1, 'youtube', 'live', 20, 1), (1, 'youtube', 'videos', 21, 0),
                    (1, 'twitch', 'videos', 22, 1), (2, 'twitch', 'live', 23, 1),
                    (3, 'youtube', 'live', 24, 1), (4, 'twitch', 'live', 25, 1)]
        result = streamer_audit.summarize(creators, channels, {10, 11}, {20, 21, 22, 23, 24, 25},
                                         {'youtube', 'twitch'},
                                         channel_parents={20: 10, 21: 10, 22: 11, 23: 10, 24: 11, 25: 10})
        self.assertEqual(result['shared_categories'], 1)
        self.assertEqual(result['wrong_category'], 1)
        self.assertEqual(result['missing_expected'], 2)
        self.assertEqual(result['unexpected_active'], 1)
        self.assertEqual(result['invalid_platforms'], 1)
        self.assertEqual(result['orphan_rows'], 1)
        self.assertTrue(all(isinstance(value, int) for value in result.values()))
        self.assertNotIn('secret-handle', str(result))

    def test_parent_not_in_cache_or_missing_creator_is_not_reported_as_wrong_category(self):
        result = streamer_audit.summarize([(1, 10, '{"twitch":"handle"}')],
                                         [(1, 'twitch', 'live', 20, 1), (2, 'twitch', 'live', 21, 1)],
                                         set(), {20, 21}, {'twitch'}, channel_parents={20: 30, 21: 30})
        self.assertEqual(result['wrong_category'], 0)
        self.assertEqual(result['missing_expected'], 0)
        self.assertEqual(result['orphan_rows'], 1)
