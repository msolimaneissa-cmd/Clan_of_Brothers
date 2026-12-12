"""Synthetic, isolated rehearsal only; never opens a configured application database."""
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

try:
    import encrypted_backup as backup
except ModuleNotFoundError as ex:
    if ex.name != 'cryptography':
        raise
    backup = None

MIGRATIONS = Path(__file__).resolve().parents[1] / 'migrations'


def run_migration(conn, filename):
    """Test all statements in one explicit transaction; executescript otherwise commits first."""
    script = (MIGRATIONS / filename).read_text(encoding='utf-8')
    try:
        conn.executescript('BEGIN IMMEDIATE;\n' + script + '\nCOMMIT;')
    except sqlite3.Error:
        if conn.in_transaction:
            conn.rollback()
        raise


@unittest.skipIf(backup is None, 'optional requirements-backup.txt not installed')
class MigrationRehearsalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='cb-migration-rehearsal-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / 'synthetic.db'
        self.key = bytes(range(32))
        with sqlite3.connect(self.path) as conn:
            conn.executescript('''
                CREATE TABLE streamers (
                    guild_id INTEGER, user_id INTEGER, followers_role_id INTEGER, category_id INTEGER,
                    ch_live INTEGER, ch_yt INTEGER, ch_fans INTEGER,
                    PRIMARY KEY (guild_id,user_id));
                CREATE TABLE streamer_channels (
                    guild_id INTEGER, user_id INTEGER, platform TEXT, kind TEXT,
                    channel_id INTEGER, active INTEGER,
                    PRIMARY KEY (guild_id,user_id,platform,kind));
                CREATE TABLE streamer_platform_state (
                    guild_id INTEGER, user_id INTEGER, platform TEXT,
                    PRIMARY KEY (guild_id,user_id,platform));
                CREATE TABLE existing_data (value TEXT);
            ''')
            conn.execute("INSERT INTO existing_data VALUES ('synthetic-only')")

    def test_all_migrations_backup_restore_and_constraints(self):
        before = self.root / 'before.enc'
        backup.create_backup(str(self.path), str(before), self.key)
        with sqlite3.connect(self.path) as conn:
            # الترتيب التنفيذي رقمي بالـphase (الترتيب الأبجدي كان ينفّذ phase20/21 قبل phase2/3)
            scripts = sorted((path.name for path in MIGRATIONS.glob('phase*.sql')),
                             key=lambda n: int(re.match(r'phase(\d+)_', n).group(1)))
            self.assertEqual(scripts, [
                'phase1_panel_publish_attempts.sql', 'phase2_room_reservations.sql',
                'phase3_content_outbox.sql', 'phase4_content_settings.sql',
                'phase5_content_game_preferences.sql', 'phase6_gift_transfers.sql',
                'phase7_xp_receipts_and_epoch.sql', 'phase8_room_recovery.sql',
                'phase9_room_cleanup_lfg.sql', 'phase11_dynamic_news.sql',
                'phase12_shop_control.sql', 'phase13_admin_reconciliation.sql',
                'phase14_legacy_effect_intents.sql', 'phase15_streamer_effect_intents.sql',
                'phase16_operations_and_ticket_feedback.sql', 'phase18_temp_voice_delete_intents.sql',
                'phase19_member_content_notifications.sql', 'phase20_shop_service_attempts_key.sql',
                'phase21_room_reservations_multi_team.sql'])
            for script in scripts:
                run_migration(conn, script)
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            self.assertEqual(conn.execute('SELECT value FROM existing_data').fetchone(), ('synthetic-only',))
            conn.execute("INSERT INTO game_room_reservations VALUES (1,'game','recorded',?,8,1)", ('a' * 32,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO game_room_reservations VALUES (1,'other','recorded',?,8,1)", ('b' * 32,))
            conn.execute("INSERT INTO content_outbox VALUES (1,'src','a',9,'sent',?,10,1)", ('a' * 32,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO content_outbox VALUES (1,'src','b',9,'sent',?,10,1)", ('b' * 32,))
            conn.execute('INSERT INTO verification_events VALUES (1,2,100)')
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute('INSERT INTO verification_events VALUES (1,2,101)')
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO anti_nuke_events (guild_id,bucket,created_at) VALUES (1,'invalid',100)")
            conn.execute("INSERT INTO admin_daily_summary_receipts VALUES (1,'2030-01-01','reserved',?,NULL,100,100)",
                         ('c' * 32,))
            conn.execute("INSERT INTO ticket_lifecycle VALUES (1,11,2,'support',0,100,'open',NULL,NULL)")
            conn.execute("INSERT INTO ticket_rating_requests VALUES (?,1,11,2,-11,0,100,200,NULL,'reserved',NULL)",
                         ('d' * 32,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO ticket_rating_requests VALUES (?,1,11,2,-11,0,100,200,NULL,'reserved',NULL)",
                             ('e' * 32,))
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO ticket_rating_requests VALUES (?,1,12,3,-12,4,100,200,NULL,'reserved',NULL)",
                             ('f' * 32,))
            indexes = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertTrue({'idx_verification_events_day', 'idx_anti_nuke_events_day',
                             'idx_ticket_lifecycle_day', 'idx_ticket_ratings_state'} <= indexes)
        after = self.root / 'after.enc'
        backup.create_backup(str(self.path), str(after), self.key)
        restored_before, restored_after = self.root / 'before.db', self.root / 'after.db'
        backup.restore_backup(str(before), str(restored_before), self.key)
        backup.restore_backup(str(after), str(restored_after), self.key)
        with sqlite3.connect(restored_before) as conn:
            self.assertEqual(conn.execute('SELECT value FROM existing_data').fetchone(), ('synthetic-only',))
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='content_outbox'").fetchone())
        with sqlite3.connect(restored_after) as conn:
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone(), ('ok',))
            self.assertEqual(conn.execute('SELECT value FROM existing_data').fetchone(), ('synthetic-only',))
            self.assertEqual(conn.execute('SELECT count(*) FROM content_outbox').fetchone(), (1,))

    def test_duplicate_room_index_fails_atomically_and_preserves_existing_rows(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('CREATE TABLE game_room_reservations (guild_id INTEGER, game_id TEXT, '
                         'state TEXT, attempt_nonce TEXT, channel_id INTEGER, updated_at REAL)')
            conn.executemany('INSERT INTO game_room_reservations VALUES (?,?,?,?,?,?)', [
                (1, 'a', 'recorded', 'a', 10, 1), (1, 'b', 'recorded', 'b', 10, 1)])
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                run_migration(conn, 'phase2_room_reservations.sql')
            self.assertEqual(conn.execute('SELECT count(*) FROM game_room_reservations').fetchone(), (2,))
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='game_room_owner_reservations'").fetchone())
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone(), ('ok',))

    def test_duplicate_content_index_fails_atomically_and_preserves_existing_rows(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute('CREATE TABLE content_outbox (guild_id INTEGER, source TEXT, external_id TEXT, '
                         'channel_id INTEGER, state TEXT, attempt_nonce TEXT, message_id INTEGER, updated_at REAL)')
            conn.executemany('INSERT INTO content_outbox VALUES (?,?,?,?,?,?,?,?)', [
                (1, 'src', 'a', 9, 'sent', 'a', 10, 1), (1, 'src', 'b', 9, 'sent', 'b', 10, 1)])
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                run_migration(conn, 'phase3_content_outbox.sql')
            self.assertEqual(conn.execute('SELECT count(*) FROM content_outbox').fetchone(), (2,))
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='content_outbox_message_unique'").fetchone())
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone(), ('ok',))
