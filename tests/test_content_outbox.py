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

    def test_two_offers_cannot_share_message_even_without_index_under_concurrency(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('DROP INDEX content_outbox_message_unique')
        tokens = [outbox.reserve(self.path, 1, 'games', item, 2) for item in ('a', 'b')]
        def attempt(pair):
            identity, nonce = pair
            try:
                outbox.mark_sent(self.path, 1, 'games', identity, nonce, 2, 3)
                return True
            except outbox.OutboxConflict:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, zip(('a', 'b'), tokens)))
        self.assertEqual(sorted(results), [False, True])
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM content_outbox WHERE state='sent'").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM content_outbox WHERE state='reserved'").fetchone()[0], 1)

    def test_old_conflicting_message_references_block_read_and_index_creation(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('DROP INDEX content_outbox_message_unique')
            conn.executemany("INSERT INTO content_outbox VALUES (1, 'games', ?, ?, 'sent', ?, 3, 1)",
                             [('a', 2, 'a'*32), ('b', 4, 'b'*32)])
        with self.assertRaises(outbox.OutboxConflict):
            outbox.get_unique(self.path, 1, 'games', 'a')
        with sqlite3.connect(self.path) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute('CREATE UNIQUE INDEX content_outbox_message_unique '
                             'ON content_outbox (guild_id, message_id) WHERE message_id IS NOT NULL')
            self.assertEqual(conn.execute('SELECT count(*) FROM content_outbox').fetchone()[0], 2)

    def test_index_rejects_direct_duplicate_and_preserves_intents(self):
        first = outbox.reserve(self.path, 1, 'games', 'a', 2)
        outbox.mark_sent(self.path, 1, 'games', 'a', first, 2, 3)
        self.assertEqual(outbox.get_unique(self.path, 1, 'games', 'a'), (2, 'sent', first, 3))
        with sqlite3.connect(self.path) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO content_outbox VALUES (1, 'games', 'b', 4, 'sent', ?, 3, 1)", ('b'*32,))
            self.assertEqual(conn.execute('SELECT count(*) FROM content_outbox').fetchone()[0], 1)
        self.assertIsNone(outbox.get_unique(self.path, 1, 'games', 'missing'))

    def test_failed_commit_transition_preserves_reserved_intent(self):
        nonce = outbox.reserve(self.path, 1, 'games', 'a', 2)
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_sent BEFORE UPDATE ON content_outbox "
                         "WHEN NEW.state='sent' BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            outbox.mark_sent(self.path, 1, 'games', 'a', nonce, 2, 3)
        self.assertEqual(outbox.get_unique(self.path, 1, 'games', 'a'), (2, 'reserved', nonce, None))
        with self.assertRaises(outbox.OutboxConflict):
            outbox.reserve(self.path, 1, 'games', 'a', 2)

    def test_audit_counts_only_filtered_guild_without_writes(self):
        a = outbox.reserve(self.path, 1, 'games', 'secret-a', 2)
        b = outbox.reserve(self.path, 1, 'games', 'secret-b', 2)
        c = outbox.reserve(self.path, 1, 'games', 'secret-c', 2)
        outbox.mark_unknown(self.path, 1, 'games', 'secret-b', b)
        outbox.mark_sent(self.path, 1, 'games', 'secret-c', c, 2, 3)
        outbox.reserve(self.path, 2, 'games', 'secret-d', 2)
        with sqlite3.connect(self.path) as conn:
            before = conn.execute('SELECT * FROM content_outbox ORDER BY guild_id,external_id').fetchall()
        counts, truncated = outbox.audit(self.path, 1)
        self.assertEqual(counts, {'reserved': 1, 'unknown': 1, 'sent': 1, 'invalid': 0, 'shared_message': 0})
        self.assertFalse(truncated)
        self.assertNotIn(a, str(counts))
        self.assertNotIn('secret', str(counts))
        self.assertTrue(outbox.audit(self.path, 1, limit=2)[1])
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute('SELECT * FROM content_outbox ORDER BY guild_id,external_id').fetchall(), before)

    def test_audit_malformed_and_duplicate_legacy_rows(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('DROP INDEX content_outbox_message_unique')
            conn.executemany("INSERT INTO content_outbox VALUES (1, 'games', ?, ?, 'sent', ?, 3, 1)",
                             [('a', 2, 'a'*32), ('b', 4, 'b'*32), ('c', 5, 'bad')])
        counts, truncated = outbox.audit(self.path, 1)
        self.assertFalse(truncated)
        self.assertEqual(counts['sent'], 2)
        self.assertEqual(counts['invalid'], 1)
        self.assertEqual(counts['shared_message'], 2)

    def test_audit_missing_database_or_schema_fails_without_creation(self):
        missing = os.path.join(self.tmp.name, 'missing.db')
        with self.assertRaises(sqlite3.OperationalError):
            outbox.audit(missing, 1)
        self.assertFalse(os.path.exists(missing))
        with sqlite3.connect(self.path) as conn:
            conn.execute('DROP TABLE content_outbox')
        with self.assertRaises(sqlite3.OperationalError):
            outbox.audit(self.path, 1)
        with self.assertRaises(ValueError):
            outbox.audit(self.path, 1, limit=0)
