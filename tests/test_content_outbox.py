"""Synthetic content outbox fixtures; no Discord or production database."""
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import content_outbox as outbox


class ContentOutboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-content-outbox-')
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'test.db')
        migration = Path(__file__).resolve().parents[1] / 'migrations/phase3_content_outbox.sql'
        with sqlite3.connect(self.path) as conn:
            conn.executescript(migration.read_text(encoding='utf-8'))

    def test_uncertain_never_reserves_again_and_can_only_record_matching_nonce(self):
        nonce = outbox.reserve(self.path, 1, 'games', 'offer', 2)
        outbox.mark_unknown(self.path, 1, 'games', 'offer', nonce)
        with self.assertRaises(outbox.OutboxConflict):
            outbox.reserve(self.path, 1, 'games', 'offer', 2)
        with self.assertRaises(outbox.OutboxConflict):
            outbox.mark_sent(self.path, 1, 'games', 'offer', '0' * 32, 2, 3)
        outbox.mark_sent(self.path, 1, 'games', 'offer', nonce, 2, 3)
        self.assertEqual(outbox.get(self.path, 1, 'games', 'offer'), (2, 'sent', nonce, 3))

    def test_parallel_reservation_has_one_winner(self):
        def reserve():
            try:
                return outbox.reserve(self.path, 1, 'games', 'offer', 2)
            except outbox.OutboxConflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: reserve(), range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)

    def test_database_must_exist_and_channel_mismatch_preserves_intent(self):
        missing = os.path.join(self.tmp.name, 'missing.db')
        with self.assertRaises(sqlite3.OperationalError):
            outbox.reserve(missing, 1, 'games', 'offer', 2)
        self.assertFalse(os.path.exists(missing))
        nonce = outbox.reserve(self.path, 1, 'games', 'offer', 2)
        with self.assertRaises(outbox.OutboxConflict):
            outbox.mark_sent(self.path, 1, 'games', 'offer', nonce, 4, 3)
        self.assertEqual(outbox.get(self.path, 1, 'games', 'offer'), (2, 'reserved', nonce, None))
