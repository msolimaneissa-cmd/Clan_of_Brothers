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
