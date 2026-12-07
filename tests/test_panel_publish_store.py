"""Synthetic SQLite tests; never use application or production data."""
import json
import os
import select
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import panel_publish_store as store


class PanelPublishStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="cb-panel-ledger-")
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "synthetic.db")
        schema = Path("migrations/phase1_panel_publish_attempts.sql").read_text(encoding="utf-8")
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE guild_cfg (guild_id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
            db.executescript(schema)
            db.execute("INSERT INTO guild_cfg VALUES (?,?)", (1, json.dumps({"panels": {}})))

    def cfg(self):
        with sqlite3.connect(self.path) as db:
            return json.loads(db.execute("SELECT data FROM guild_cfg WHERE guild_id=1").fetchone()[0])

    def row(self, key="gate"):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT status,message_id FROM panel_publish_attempts "
                              "WHERE guild_id=1 AND panel_key=?", (key,)).fetchone()

    def test_reservation_commits_before_send_and_record_is_retained(self):
        store.reserve(self.path, 1, "gate", 2, None, "a" * 32)
        self.assertEqual(self.row(), ("pending", None))
        store.record_sent(self.path, 1, "gate", 2, 3, None, "a" * 32)
        self.assertEqual(self.row(), ("recorded", 3))
        self.assertEqual(self.cfg()["panels"]["gate"]["msg"], 3)
        with self.assertRaises((RuntimeError, sqlite3.IntegrityError)):
            store.reserve(self.path, 1, "gate", 2, None, "a" * 32)

    def test_pending_blocks_retry_and_adoption_after_restart(self):
        store.reserve(self.path, 1, "gate", 2, None, "a" * 32)
        with self.assertRaises(sqlite3.IntegrityError):
            store.reserve(self.path, 1, "gate", 2, None, "a" * 32)
        with self.assertRaises(RuntimeError):
            store.adopt(self.path, 1, "gate", 2, 3, None)
        self.assertEqual(self.row(), ("pending", None))
        self.assertEqual(self.cfg(), {"panels": {}})

    def test_changed_config_rolls_back_finalization_and_keeps_pending(self):
        store.reserve(self.path, 1, "gate", 2, None, "a" * 32)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE guild_cfg SET data=? WHERE guild_id=1",
                       (json.dumps({"panels": {"gate": {"ch": 2, "msg": 8}}}),))
        with self.assertRaises(RuntimeError):
            store.record_sent(self.path, 1, "gate", 2, 3, None, "a" * 32)
        self.assertEqual(self.row(), ("pending", None))
        self.assertEqual(self.cfg()["panels"]["gate"]["msg"], 8)

    def test_trigger_failure_during_save_rolls_back_both_writes(self):
        store.reserve(self.path, 1, "gate", 2, None, "a" * 32)
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TRIGGER fail_ledger BEFORE UPDATE ON panel_publish_attempts "
                       "BEGIN SELECT RAISE(ABORT,'simulated failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            store.record_sent(self.path, 1, "gate", 2, 3, None, "a" * 32)
        self.assertEqual(self.row(), ("pending", None))
        self.assertEqual(self.cfg(), {"panels": {}})

    def test_adoption_is_atomic_and_refuses_reuse_for_a_different_message(self):
        store.adopt(self.path, 1, "gate", 2, 3, None)
        self.assertEqual(self.row(), ("adopted", 3))
        self.assertEqual(self.cfg()["panels"]["gate"]["msg"], 3)
        with self.assertRaises((RuntimeError, sqlite3.IntegrityError)):
            store.reserve(self.path, 1, "gate", 2, None, "a" * 32)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE guild_cfg SET data=? WHERE guild_id=1", (json.dumps({"panels": {}}),))
        with self.assertRaises(RuntimeError):
            store.adopt(self.path, 1, "gate", 2, 4, None)
        self.assertEqual(self.row(), ("adopted", 3))

    def test_roles_and_duplicate_reference_guard(self):
        store.adopt(self.path, 1, "roles_ranks", 2, 3, None)
        self.assertEqual(self.cfg()["panels"]["roles_multi"], [0, 3])
        with self.assertRaises(RuntimeError):
            store.adopt(self.path, 1, "gate", 2, 3, None)
        self.assertIsNone(self.row())

    def test_missing_schema_or_missing_database_fails_without_creating_anything(self):
        absent = os.path.join(self.tmp.name, "absent.db")
        with self.assertRaises(sqlite3.OperationalError):
            store.reserve(absent, 1, "gate", 2, None, "a" * 32)
        self.assertFalse(os.path.exists(absent))
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE panel_publish_attempts")
        with self.assertRaises(sqlite3.OperationalError):
            store.reserve(self.path, 1, "gate", 2, None, "a" * 32)
        self.assertEqual(self.cfg(), {"panels": {}})

    def test_corrupt_config_and_legacy_pending_fail_closed(self):
        for value in ("not-json", json.dumps({"panel_publish_pending": {"gate": {}}})):
            with sqlite3.connect(self.path) as db:
                db.execute("UPDATE guild_cfg SET data=? WHERE guild_id=1", (value,))
            with self.assertRaises((ValueError, RuntimeError)):
                store.reserve(self.path, 1, "gate", 2, None, "a" * 32)
            self.assertIsNone(self.row())

    def test_separate_processes_cannot_both_reserve(self):
        script = ("import sys,sqlite3,panel_publish_store as s; "
                  "print('ready',flush=True); sys.stdin.readline(); "
                  "s.reserve(sys.argv[1],1,'gate',2,None,'a'*32)")
        processes = []
        try:
            for _ in range(2):
                process = subprocess.Popen([sys.executable, "-c", script, self.path],
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True)
                processes.append(process)
                ready, _, _ = select.select([process.stdout], [], [], 10)
                self.assertTrue(ready, "child failed to start within timeout")
                self.assertEqual(process.stdout.readline().strip(), "ready")
            for process in processes:
                process.stdin.write("go\n")
                process.stdin.flush()
            codes = []
            for process in processes:
                process.communicate(timeout=15)
                codes.append(process.returncode)
            self.assertEqual(codes.count(0), 1)
            self.assertEqual(len([code for code in codes if code != 0]), 1)
            self.assertEqual(self.row(), ("pending", None))
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)

    def test_reserve_and_adopt_race_cannot_both_succeed(self):
        script = ("import sys,panel_publish_store as s; "
                  "print('ready',flush=True); sys.stdin.readline(); "
                  "(s.reserve(sys.argv[1],1,'gate',2,None,'a'*32) if sys.argv[2]=='reserve' "
                  "else s.adopt(sys.argv[1],1,'gate',2,3,None))")
        processes = []
        try:
            for mode in ("reserve", "adopt"):
                process = subprocess.Popen([sys.executable, "-c", script, self.path, mode],
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True)
                processes.append(process)
                ready, _, _ = select.select([process.stdout], [], [], 10)
                self.assertTrue(ready, "child failed to start within timeout")
                self.assertEqual(process.stdout.readline().strip(), "ready")
            for process in processes:
                process.stdin.write("go\n")
                process.stdin.flush()
            codes = []
            for process in processes:
                process.communicate(timeout=15)
                codes.append(process.returncode)
            self.assertEqual(codes.count(0), 1)
            self.assertIn(self.row()[0], ("pending", "adopted"))
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)

    def test_synthetic_backup_and_restore_of_manual_migration(self):
        original = os.path.join(self.tmp.name, "before.db")
        with sqlite3.connect(original) as db:
            db.execute("CREATE TABLE guild_cfg (guild_id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("INSERT INTO guild_cfg VALUES (1, ?)", (json.dumps({"example": "synthetic"}),))
        backup = os.path.join(self.tmp.name, "backup.db")
        with sqlite3.connect(original) as src, sqlite3.connect(backup) as dst:
            src.backup(dst)
        schema = Path("migrations/phase1_panel_publish_attempts.sql").read_text(encoding="utf-8")
        with sqlite3.connect(original) as db:
            db.executescript(schema)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        restored = os.path.join(self.tmp.name, "restored.db")
        with sqlite3.connect(backup) as src, sqlite3.connect(restored) as dst:
            src.backup(dst)
        with sqlite3.connect(restored) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(json.loads(db.execute("SELECT data FROM guild_cfg WHERE guild_id=1").fetchone()[0]),
                             {"example": "synthetic"})
            self.assertEqual(db.execute("SELECT count(*) FROM sqlite_master WHERE type='table' "
                                        "AND name='panel_publish_attempts'").fetchone()[0], 0)

    def test_legacy_approval_requires_absent_ledger_and_clean_config(self):
        with self.assertRaises(RuntimeError):
            store.adopt_without_ledger(self.path, 1, "gate", 2, 3, None)
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE panel_publish_attempts")
            db.execute("UPDATE guild_cfg SET data=? WHERE guild_id=1", ("invalid-json",))
        with self.assertRaises(ValueError):
            store.adopt_without_ledger(self.path, 1, "gate", 2, 3, None)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE guild_cfg SET data=? WHERE guild_id=1",
                       (json.dumps({"panel_publish_pending": {"gate": {}}}),))
        with self.assertRaises(RuntimeError):
            store.adopt_without_ledger(self.path, 1, "gate", 2, 3, None)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE guild_cfg SET data=? WHERE guild_id=1", (json.dumps({"other": "preserved"}),))
        store.adopt_without_ledger(self.path, 1, "gate", 2, 3, None)
        self.assertEqual(self.cfg()["panels"]["gate"]["msg"], 3)
        self.assertEqual(self.cfg()["other"], "preserved")

    def test_crash_after_reservation_does_not_release_it(self):
        script = ("import os,sys,panel_publish_store as s; "
                  "s.reserve(sys.argv[1],1,'gate',2,None,'a'*32); os._exit(0)")
        completed = subprocess.run([sys.executable, "-c", script, self.path],
                                   capture_output=True, timeout=10, check=False)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(self.row(), ("pending", None))
        with self.assertRaises(sqlite3.IntegrityError):
            store.reserve(self.path, 1, "gate", 2, None, "a" * 32)

    def test_read_status_reports_pending_recorded_and_absence(self):
        self.assertIsNone(store.get_attempt(self.path, 1, "gate"))
        store.reserve(self.path, 1, "gate", 2, None, "a" * 32)
        self.assertEqual(store.get_attempt(self.path, 1, "gate"), (2, "pending", None, "a" * 32))
        store.record_sent(self.path, 1, "gate", 2, 3, None, "a" * 32)
        self.assertEqual(store.get_attempt(self.path, 1, "gate"), (2, "recorded", 3, "a" * 32))

    def test_finalize_idempotent_only_for_the_same_attempt_and_message(self):
        store.reserve(self.path, 1, "gate", 2, None, "a" * 32)
        with self.assertRaises(RuntimeError):
            store.record_sent(self.path, 1, "gate", 2, 3, None, "b" * 32)
        self.assertEqual(self.row(), ("pending", None))
        store.record_sent(self.path, 1, "gate", 2, 3, None, "a" * 32)
        store.record_sent(self.path, 1, "gate", 2, 3, None, "a" * 32)
        with self.assertRaises(RuntimeError):
            store.record_sent(self.path, 1, "gate", 2, 4, None, "a" * 32)
        self.assertEqual(self.row(), ("recorded", 3))
        self.assertEqual(self.cfg()["panels"]["gate"]["msg"], 3)

    def test_marker_uniqueness_and_format_are_enforced(self):
        for invalid in ("wrong", "A" * 32, "a" * 33):
            with self.assertRaises(ValueError):
                store.reserve(self.path, 1, "gate", 2, None, invalid)
        store.reserve(self.path, 1, "gate", 2, None, "a" * 32)
        with self.assertRaises(sqlite3.IntegrityError):
            store.reserve(self.path, 1, "rules", 2, None, "a" * 32)

    def test_competing_finalizers_with_same_message_are_idempotent(self):
        store.reserve(self.path, 1, "gate", 2, None, "a" * 32)
        script = ("import sys,panel_publish_store as s; print('ready',flush=True); "
                  "sys.stdin.readline(); s.record_sent(sys.argv[1],1,'gate',2,3,None,'a'*32)")
        processes = []
        try:
            for _ in range(2):
                process = subprocess.Popen([sys.executable, "-c", script, self.path],
                                           stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, text=True)
                processes.append(process)
                ready, _, _ = select.select([process.stdout], [], [], 10)
                self.assertTrue(ready, "child failed to start within timeout")
                self.assertEqual(process.stdout.readline().strip(), "ready")
            for process in processes:
                process.stdin.write("go\n")
                process.stdin.flush()
            for process in processes:
                process.communicate(timeout=15)
                self.assertEqual(process.returncode, 0)
            self.assertEqual(self.row(), ("recorded", 3))
            self.assertEqual(self.cfg()["panels"]["gate"]["msg"], 3)
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)

    def test_role_adoption_records_channel_and_keeps_other_role_slots(self):
        with sqlite3.connect(self.path) as db:
            cfg = {"panels": {"roles_multi": [20, 0, 22], "roles_multi_channels": [9, 0, 8]}}
            db.execute("UPDATE guild_cfg SET data=? WHERE guild_id=1", (json.dumps(cfg),))
        store.adopt(self.path, 1, "roles_ranks", 2, 3, None)
        panels = self.cfg()["panels"]
        self.assertEqual(panels["roles_multi"], [20, 3, 22])
        self.assertEqual(panels["roles_multi_channels"], [9, 2, 8])
        self.assertEqual(store._reference(panels, "roles_ranks"), (2, 3))

    def test_role_reference_channel_change_rejects_stale_approval(self):
        cfg = {"panels": {"roles_multi": [0, 7], "roles_multi_channels": [0, 2]}}
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE guild_cfg SET data=? WHERE guild_id=1", (json.dumps(cfg),))
        expected = store._reference(cfg["panels"], "roles_ranks")
        cfg["panels"]["roles_multi_channels"][1] = 9
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE guild_cfg SET data=? WHERE guild_id=1", (json.dumps(cfg),))
        with self.assertRaises(RuntimeError):
            store.adopt(self.path, 1, "roles_ranks", 2, 3, expected)
        self.assertEqual(self.cfg(), cfg)

    def test_missing_legacy_role_channels_are_compatible_without_guessing_new_ids(self):
        cfg = {"panels": {"roles_multi": [20, 21, 22]}}
        self.assertEqual(store._reference(cfg["panels"], "roles_ranks"), (None, 21))
        store._store_ref(cfg, "roles_ranks", 2, 3)
        self.assertEqual(cfg["panels"]["roles_multi_channels"], [0, 2])
        self.assertEqual(cfg["panels"]["roles_multi"], [20, 3, 22])
