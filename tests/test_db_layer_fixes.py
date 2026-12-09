"""Focused coverage for the E-batch DB layer fixes (H21-H25, M16/M24-M26, L36-L39).

All fixtures are synthetic SQLite in temporary directories; no Discord I/O.
"""
import calendar
import hashlib
import logging
import os
import sqlite3
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

import backup_cli
import encrypted_backup
import migration_readiness
from db import backup, config_store, connection, maintenance, migration_runner, operations, xp, xp_actions
from db.xp import DISCORD_EPOCH_MS


# ═══════════════ مساعدات صناعية مشتركة ═══════════════

def _ts(day):
    """Epoch seconds (UTC midnight) for an ISO day string."""
    return calendar.timegm(time.strptime(day, "%Y-%m-%d"))


@pytest.fixture
def runtime_db(tmp_path):
    """A fully bootstrapped runtime database path (all phase tables present)."""
    path = tmp_path / "runtime.sqlite"
    db = connection.open_runtime(str(path), {}, bootstrap_phase_schema=True)
    db.close()
    return str(path)


# ═══════════════ H21 — config_store ═══════════════

def test_cfg_update_re_reads_inside_the_transaction_and_rolls_back_on_error():
    with sqlite3.connect(":memory:", isolation_level=None) as db:
        from db import schema
        schema.initialize_schema(db, {})
        config_store.save(db, 1, {"seeded": "panel-write"})
        seen = {}

        def mutation(data):
            seen["snapshot"] = dict(data)
            data["updated"] = "bot-write"

        result = config_store.cfg_update(db, 1, mutation)
        assert seen["snapshot"] == {"seeded": "panel-write"}
        assert result == {"seeded": "panel-write", "updated": "bot-write"}
        assert config_store.get(db, 1) == {"seeded": "panel-write", "updated": "bot-write"}

        def failing(_data):
            raise RuntimeError("synthetic mutation failure")

        with pytest.raises(RuntimeError):
            config_store.cfg_update(db, 1, failing)
        assert config_store.get(db, 1) == {"seeded": "panel-write", "updated": "bot-write"}
        assert not db.in_transaction


def test_cfg_update_on_corrupt_row_raises_and_leaves_row_untouched():
    with sqlite3.connect(":memory:", isolation_level=None) as db:
        from db import schema
        schema.initialize_schema(db, {})
        db.execute("INSERT INTO guild_cfg (guild_id, data) VALUES (2, 'corrupt-{')")
        with pytest.raises(config_store.ConfigCorruptionError):
            config_store.cfg_update(db, 2, lambda data: data.__setitem__("a", 1))
        assert db.execute("SELECT data FROM guild_cfg WHERE guild_id=2").fetchone()[0] == "corrupt-{"


def test_corrupt_json_raises_config_corruption_error_wrapping_json_error():
    with sqlite3.connect(":memory:", isolation_level=None) as db:
        from db import schema
        schema.initialize_schema(db, {})
        db.execute("INSERT INTO guild_cfg (guild_id, data) VALUES (3, '{oops')")
        with pytest.raises(config_store.ConfigCorruptionError) as exc_info:
            config_store.get(db, 3)
        # التغليف: سبب الخطأ الأصلي json.JSONDecodeError محفوظ في السلسلة
        import json
        assert isinstance(exc_info.value.__cause__, json.JSONDecodeError)


# ═══════════════ H22 — xp symmetry + non-negative ═══════════════

@pytest.fixture
def xp_db(tmp_path):
    path = tmp_path / "xp.sqlite"
    with sqlite3.connect(path) as conn:
        from db import schema
        schema.initialize_schema(conn, {})
        conn.execute("INSERT INTO xp (guild_id,user_id,xp) VALUES (1,2,100)")
        conn.execute("INSERT INTO xp_month (guild_id,user_id,month,xp) VALUES (1,2,'2030-01',40)")
        conn.execute("INSERT INTO xp_week (guild_id,user_id,week,xp) VALUES (1,2,'2030-W01',10)")
    return str(path)


def test_adjust_debit_is_symmetric_across_total_month_and_week(xp_db):
    with closing_conn(xp_db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        old, new = xp.adjust_locked(conn, 1, 2, -30, "2030-01", "2030-W01")
        conn.commit()
    assert (old, new) == (100, 70)
    with sqlite3.connect(xp_db) as conn:
        assert conn.execute("SELECT xp FROM xp WHERE user_id=2").fetchone() == (70,)
        assert conn.execute("SELECT xp FROM xp_month").fetchone() == (10,)
        assert conn.execute("SELECT xp FROM xp_week").fetchone() == (0,)


def test_adjust_period_balances_floor_at_zero_and_never_go_negative(xp_db):
    with closing_conn(xp_db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        xp.adjust_locked(conn, 1, 2, -25, "2030-02", "2030-W02")
        conn.commit()
    with sqlite3.connect(xp_db) as conn:
        # الإجمالي خُزم؛ صفوف الفترات الغائبة لا تُنشأ ولا تصير سالبة
        assert conn.execute("SELECT xp FROM xp WHERE user_id=2").fetchone() == (75,)
        assert conn.execute("SELECT xp FROM xp_month").fetchone() == (40,)
        assert conn.execute("SELECT COUNT(*) FROM xp_week").fetchone() == (1,)


def test_adjust_credit_keeps_inserting_period_rows(xp_db):
    with closing_conn(xp_db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        xp.adjust_locked(conn, 1, 2, 50, "2030-01", "2030-W01")
        conn.commit()
    with sqlite3.connect(xp_db) as conn:
        assert conn.execute("SELECT xp FROM xp_month").fetchone() == (90,)
        assert conn.execute("SELECT xp FROM xp_week").fetchone() == (60,)


def test_adjust_over_debit_raises_insufficient_and_rolls_back(xp_db):
    with closing_conn(xp_db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(xp.InsufficientXP):
            xp.adjust_locked(conn, 1, 2, -500, "2030-01", "2030-W01")
        if conn.in_transaction:
            conn.rollback()
    with sqlite3.connect(xp_db) as conn:
        assert conn.execute("SELECT xp FROM xp WHERE user_id=2").fetchone() == (100,)
        assert conn.execute("SELECT xp FROM xp_month").fetchone() == (40,)


def test_runtime_enables_foreign_keys_pragma(tmp_path):
    db = connection.open_runtime(str(tmp_path / "fk.sqlite"), {})
    try:
        assert db.execute("PRAGMA foreign_keys").fetchone() == (1,)
    finally:
        db.close()


class closing_conn:
    """Context manager mirroring the closing() helper for file-based fixtures."""

    def __init__(self, path):
        self._ctx = None
        self._path = path

    def __enter__(self):
        self._ctx = sqlite3.connect(self._path, isolation_level=None)
        return self._ctx

    def __exit__(self, *_exc):
        self._ctx.close()
        return False


# ═══════════════ H24 — invite wipe barrier ═══════════════

def test_invite_respects_wipe_epoch_barrier(runtime_db):
    wipe_time = 1_900_000_000.0
    cutoff = (int(wipe_time * 1000) - DISCORD_EPOCH_MS) << 22
    with sqlite3.connect(runtime_db) as conn:
        conn.execute("INSERT INTO xp_wipe_epochs (guild_id, cutoff_snowflake) VALUES (1, ?)", (cutoff,))
    fresh = [("code1", 3, 9)]

    # حدث قبل الحاجز: يُرفض بالكامل ولا يُعيد إحياء العدّادات المحوكة
    with pytest.raises(xp.StaleInteraction):
        xp_actions.invite(runtime_db, 1, 77, 9, "code1", wipe_time - 3600, False, 50, [], "2030-01",
                          "2030-W01", [], fresh)
    with sqlite3.connect(runtime_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM invite_members").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM invite_cache").fetchone() == (0,)
        assert conn.execute("SELECT xp FROM xp WHERE user_id=9").fetchone() is None

    # حدث بعد الحاجز: يُسجَّل ويُمنح XP كالمعتاد
    rewards, levels = xp_actions.invite(runtime_db, 1, 78, 9, "code1", wipe_time + 3600, False, 50, [],
                                        "2030-01", "2030-W01", [], fresh)
    assert levels is not None and levels[1] > levels[0]
    with sqlite3.connect(runtime_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM invite_members").fetchone() == (1,)
        assert conn.execute("SELECT xp FROM xp WHERE user_id=9").fetchone()[0] > 0


# ═══════════════ H25 — maintenance purge ═══════════════

def _seed_purge_tables(path):
    extra = """
        CREATE TABLE IF NOT EXISTS daily_quests (
            guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, day_key TEXT NOT NULL,
            q1_done INTEGER NOT NULL DEFAULT 0, q2_done INTEGER NOT NULL DEFAULT 0,
            q3_done INTEGER NOT NULL DEFAULT 0, bonus_claimed INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, user_id, day_key));
        CREATE TABLE IF NOT EXISTS gift_daily (
            guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, day_key TEXT NOT NULL,
            amount INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (guild_id, user_id, day_key));
    """
    old = _ts("2030-05-20")   # أقدم من 30 يومًا قبل الحد 2030-06-01
    new = _ts("2030-06-26")   # أحدث من كل النوافذ (اليوم المرجعي 2030-07-01)
    with sqlite3.connect(path) as conn:
        conn.executescript(extra)
        rows = [
            ("INSERT INTO welcome_greets VALUES (1,11,2,?,?)",
             ("2030-05-20", old), None),
            ("INSERT INTO welcome_greets VALUES (1,12,3,?,?)",
             ("2030-06-20", new), None),
            ("INSERT INTO gift_daily VALUES (1,2,?,?)", ("2030-05-20", old), ("2030-06-20", new)),
            ("INSERT INTO daily_quests (guild_id,user_id,day_key) VALUES (1,2,?)",
             ("2030-05-10",), ("2030-06-25",)),
            ("INSERT INTO gift_transfers VALUES (1,1,2,3,10,8,?)",
             ("2030-05-20",), None),
            ("INSERT INTO gift_transfers VALUES (1,2,3,4,10,8,?)",
             ("2030-06-20",), None),
            ("INSERT INTO warnings (guild_id,user_id,reason,by_id,created_at) VALUES (1,2,'r',9,?)",
             (_ts("2029-12-01"),), (new,)),
            ("INSERT INTO verification_events VALUES (1,2,?)", (old,), None),
            ("INSERT INTO verification_events VALUES (1,3,?)", (new,), None),
            ("INSERT INTO anti_nuke_events (guild_id,bucket,created_at) VALUES (1,'infra',?)",
             (old,), (new,)),
            ("INSERT INTO admin_daily_summary_receipts VALUES (1,'2030-05-20','sent',?,900,?,?)",
             ("a" * 32, old, old), None),
            ("INSERT INTO ticket_lifecycle VALUES (1,20,2,'support',0,?,'closed',?,?)",
             (old, old, _ts("2030-03-15")), None),
            ("INSERT INTO ticket_lifecycle VALUES (1,21,2,'support',0,?,'closed',?,?)",
             (new, new, new), None),
            ("INSERT INTO ticket_rating_requests VALUES (?,1,22,2,-22,0,?,?,900,'submitted',5)",
             ("b" * 32, old, old + 100), None),
            ("INSERT INTO ticket_rating_requests VALUES (?,1,23,2,-23,0,?,?,901,'submitted',5)",
             ("c" * 32, new, new + 100), None),
            ("INSERT INTO lfg_notification_receipts VALUES (1,30,2,'cs2',?)", (old,), None),
            ("INSERT INTO lfg_notification_receipts VALUES (1,31,2,'cs2',?)", (new,), None),
            ("INSERT INTO member_content_notification_receipts "
             "(guild_id,user_id,game_id,source,external_id,state,attempt_nonce,message_id,created_at,updated_at) "
             "VALUES (1,2,'cs2','steam-free','730','sent',?,900,?,?)",
             ("d" * 32, old, old), None),
            ("INSERT INTO content_outbox VALUES (1,'src','x',5,'sent',?,900,?)",
             ("e" * 32, old), None),
            ("INSERT INTO content_outbox VALUES (1,'src','y',5,'sent',?,901,?)",
             ("f" * 32, new), None),
            ("INSERT INTO streamer_effect_intents (intent_id,guild_id,user_id,operation,resource_key,"
             "state,snapshot_hash,detail,created_at,updated_at) VALUES ('i1',1,2,'sync','r1','done','h','',?,?)",
             (old, old), None),
            ("INSERT INTO streamer_effect_intents (intent_id,guild_id,user_id,operation,resource_key,"
             "state,snapshot_hash,detail,created_at,updated_at) VALUES ('i2',1,2,'sync','r2','done','h','',?,?)",
             (new, new), None),
            ("INSERT INTO legacy_effect_intents VALUES (1,'invite_delete',3,4,2,?, 'done',?,?)",
             ("g" * 32, old, old), None),
            ("INSERT INTO temp_voice_delete_intents (guild_id,channel_id,owner_id,channel_created_at,"
             "attempt_nonce,state,prepared_at,attempted_at,updated_at) VALUES (1,40,2,?,?,'deleted',?,?,?)",
             (old, "h" * 32, old, old, old), None),
            ("INSERT INTO admin_reconciliation_audit (guild_id,actor_id,record_type,record_key,attempt_id,"
             "action,message_id,reason,evidence,created_at) VALUES (1,9,'mvp','k1',?,'confirm',NULL,'r','e',?)",
             ("i" * 32, _ts("2029-12-01")), None),
            ("INSERT INTO game_room_recovery_audit (guild_id,game_id,owner_id,operator_id,attempt_nonce,"
             "reason,created_at) VALUES (1,'cs2',2,9,?,'reason',?)",
             ("j" * 32, old), None),
            ("INSERT INTO profanity_strikes VALUES (1,2,3,?)", (old,), None),
            ("INSERT INTO profanity_strikes VALUES (1,3,1,?)", (new,), None),
            ("INSERT INTO xp_month VALUES (1,2,'2030-04',5)", (), None),
            ("INSERT INTO xp_month VALUES (1,2,'2030-05',6)", (), None),
            ("INSERT INTO xp_month VALUES (1,2,'2030-06',7)", (), None),
            ("INSERT INTO xp_month VALUES (1,2,'2030-07',8)", (), None),
            ("INSERT INTO xp_week VALUES (1,2,'2030-W23',5)", (), None),
            ("INSERT INTO xp_week VALUES (1,2,'2030-W24',6)", (), None),
            ("INSERT INTO xp_week VALUES (1,2,'2030-W25',7)", (), None),
            ("INSERT INTO xp_week VALUES (1,2,'2030-W26',8)", (), None),
        ]
        for sql, old_params, new_params in rows:
            if old_params is not None:
                conn.execute(sql, old_params)
            if new_params is not None:
                conn.execute(sql, new_params)


def test_purge_expired_removes_expired_rows_and_keeps_recent(runtime_db):
    _seed_purge_tables(runtime_db)
    maintenance.purge_expired(runtime_db, "2030-06-01")
    with sqlite3.connect(runtime_db) as conn:
        def count(table, where=""):
            return conn.execute(f"SELECT COUNT(*) FROM {table} {where}").fetchone()[0]

        assert count("welcome_greets", "WHERE day_key='2030-05-20'") == 0
        assert count("welcome_greets", "WHERE day_key='2030-06-20'") == 1
        assert count("gift_daily", "WHERE day_key='2030-05-20'") == 0
        assert count("gift_daily", "WHERE day_key='2030-06-20'") == 1
        assert count("daily_quests", "WHERE day_key='2030-05-10'") == 0
        assert count("daily_quests", "WHERE day_key='2030-06-25'") == 1
        assert count("gift_transfers") == 1  # القديمة حُذفت
        assert count("warnings") == 1
        assert count("verification_events") == 1
        assert count("anti_nuke_events") == 1
        assert count("admin_daily_summary_receipts") == 0  # القديمة فقط كانت موجودة
        assert count("ticket_lifecycle", "WHERE channel_id=20") == 0
        assert count("ticket_lifecycle", "WHERE channel_id=21") == 1
        assert count("ticket_rating_requests") == 1
        assert count("lfg_notification_receipts") == 1
        assert count("member_content_notification_receipts") == 0  # القديمة حُذفت
        assert count("content_outbox", "WHERE external_id='x'") == 0
        assert count("content_outbox", "WHERE external_id='y'") == 1
        assert count("streamer_effect_intents", "WHERE intent_id='i1'") == 0
        assert count("streamer_effect_intents", "WHERE intent_id='i2'") == 1
        assert count("legacy_effect_intents") == 0
        assert count("temp_voice_delete_intents") == 0
        assert count("admin_reconciliation_audit") == 0
        assert count("game_room_recovery_audit") == 0
        assert count("profanity_strikes", "WHERE user_id=2") == 0
        assert count("profanity_strikes", "WHERE user_id=3") == 1
        # xp: يُحتفظ بأحدث 3 مفاتيح فترة فقط
        assert conn.execute("SELECT GROUP_CONCAT(month) FROM xp_month").fetchone()[0] == "2030-05,2030-06,2030-07"
        assert conn.execute("SELECT GROUP_CONCAT(week) FROM xp_week").fetchone()[0] == "2030-W24,2030-W25,2030-W26"


def test_purge_expired_skips_missing_tables_silently(tmp_path):
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE welcome_greets (guild_id INTEGER, msg_id INTEGER, greeter_id INTEGER,
                day_key TEXT, created_at REAL, PRIMARY KEY (guild_id, msg_id, greeter_id));
            CREATE TABLE warnings (id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER,
                user_id INTEGER, reason TEXT, by_id INTEGER, created_at REAL);
            INSERT INTO welcome_greets VALUES (1, 1, 2, '2030-05-20', 1.0);
            INSERT INTO warnings (guild_id, user_id, reason, by_id, created_at) VALUES (1,2,'r',9,1.0);
        """)
    # لا يوجد معظم جداول القائمة (قاعدة قديمة) — يجب أن يكتمل التنفيذ بصمت
    maintenance.purge_expired(str(path), "2030-06-01")
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM welcome_greets").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM warnings").fetchone() == (0,)


# ═══════════════ H23 — bounded shared lock ═══════════════

def test_leaked_shared_lock_times_out_with_locked_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "_LOCK_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(connection, "_LOCK_WARN_SECONDS", 0.1)
    db = connection.open_shared(str(tmp_path / "lock.sqlite"))
    leaked = threading.Lock()
    leaked.acquire()
    original = db._operation_lock
    db._operation_lock = leaked  # قفل مسرّب محاكى
    try:
        with pytest.raises(connection.LockedTimeout):
            db.execute("SELECT 1")
        assert issubclass(connection.LockedTimeout, sqlite3.OperationalError)
    finally:
        db._operation_lock = original
        leaked.release()
        db.close()


def test_lock_wait_logs_warning_after_slow_wait(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(connection, "_LOCK_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(connection, "_LOCK_WARN_SECONDS", 0.1)
    db = connection.open_shared(str(tmp_path / "warn.sqlite"))
    release = threading.Event()

    def hold_then_release():
        db._operation_lock.acquire()
        release.wait(5.0)
        db._operation_lock.release()

    holder = threading.Thread(target=hold_then_release)
    holder.start()
    time.sleep(0.05)  # تأكد أن الحامل أخذ القفل أولًا
    try:
        with caplog.at_level(logging.WARNING, logger="db.connection"):
            assert db.execute("SELECT 1").fetchone() == (1,)
        assert any("shared lock busy" in record.message for record in caplog.records)
    finally:
        release.set()
        holder.join()
        db.close()


def test_xp_separate_connection_sets_busy_timeout(xp_db):
    conn = xp.connect(xp_db)
    try:
        assert conn.execute("PRAGMA busy_timeout").fetchone() == (15000,)
    finally:
        conn.close()


# ═══════════════ M24 — migration drift comparison ═══════════════

def test_whitespace_only_ddl_drift_no_longer_blocks_startup():
    db = connection.open_runtime(":memory:", {}, auto_migrate=True)
    try:
        migrations = migration_runner.load_migrations()
        object_map, _expected, snapshots = migration_runner._expected_objects_by_migration(migrations)
        recorded = {m.name: (m.phase, m.checksum) for m in migrations}
        drifted = dict(snapshots[migrations[-1].name])
        drifted["content_outbox"] = (drifted["content_outbox"][0],
                                     "-- ملاحظة جديدة\n\n   " + drifted["content_outbox"][1])
        # فروق تعليقات/مسافات فقط تُقبل الآن
        migration_runner._validate_applied_objects(db, migrations, recorded, object_map, drifted)
        # لكن أي تغيير بنيوي حقيقي يظل فشلًا مغلقًا
        drifted["content_outbox"] = (drifted["content_outbox"][0],
                                     drifted["content_outbox"][1].replace("attempt_nonce", "nonce_x"))
        with pytest.raises(migration_runner.MigrationError, match="migration proposal"):
            migration_runner._validate_applied_objects(db, migrations, recorded, object_map, drifted)
    finally:
        db.close()


def test_object_name_comparison_is_case_insensitive():
    db = connection.open_runtime(":memory:", {}, auto_migrate=True)
    try:
        real_rows = migration_runner._object_rows

        def case_variant_rows(conn):
            rows = real_rows(conn)
            return {("CONTENT_OUTBOX" if name == "content_outbox" else name): value
                    for name, value in rows.items()}

        with patch.object(migration_runner, "_object_rows", case_variant_rows):
            # اسم الكائن المخزّن بحالة مختلفة لا يُعد انجرافًا (بحث NOCASE)
            assert migration_runner.apply_pending(db) == ()
    finally:
        db.close()


def test_orphan_objects_error_lists_objects_and_remediation():
    db = connection.open_shared(":memory:")
    try:
        db.execute("CREATE TABLE panel_publish_attempts (id INTEGER)")
        with pytest.raises(migration_runner.MigrationError) as exc_info:
            migration_runner.apply_pending(db)
        message = str(exc_info.value)
        assert "panel_publish_attempts" in message
        assert "Remediation" in message and "schema_migrations" in message
    finally:
        db.close()


# ═══════════════ L36 — phase20 rebuild ═══════════════

def test_phase20_migration_applies_on_fresh_runtime_and_is_idempotent():
    db = connection.open_runtime(":memory:", {}, auto_migrate=True)
    try:
        assert db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone() == (18,)
        assert migration_runner.apply_pending(db) == ()
        ddl = db.execute("SELECT sql FROM sqlite_master WHERE name='shop_service_attempts'").fetchone()[0]
        assert "PRIMARY KEY (guild_id, attempt_id)" in ddl
        db.execute("INSERT INTO shop_service_attempts VALUES (5, 7, ?, 1.0)", ("k" * 32,))
        db.commit()
        # المفتاح المركّب يقبل نفس attempt_id في سيرفر آخر
        db.execute("INSERT INTO shop_service_attempts VALUES (6, 7, ?, 1.0)", ("k" * 32,))
        db.commit()
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    finally:
        db.close()


def test_phase20_applies_after_phase12_was_already_recorded(tmp_path):
    path = tmp_path / "phase12.sqlite"
    # open_runtime ينشئ الجداول الأساسية (streamers وغيرها) عبر initialize_schema
    db = connection.open_runtime(str(path), {}, bootstrap_phase_schema=False)
    db.close()
    # حاكي قاعدة طبّقت المراحل 1..12 فقط (سجل كامل) ثم افتح وطبّق الباقي
    from db.migration_runner import _split_statements
    conn = sqlite3.connect(path)
    conn.execute(migration_runner._SCHEMA_MIGRATIONS_SQL)
    migrations = list(migration_readiness.validate_migration_inventory())
    for name in migrations[:11]:
        sql_text = (Path("migrations") / name).read_text(encoding="utf-8")
        for statement in _split_statements(sql_text):
            conn.execute(statement)
        conn.execute("INSERT INTO schema_migrations VALUES (?,?,?,?)",
                     (name, int(name.split("_", 1)[0][5:]),
                      hashlib.sha256(sql_text.encode("utf-8")).hexdigest(), 1.0))
    conn.execute("INSERT INTO shop_service_attempts VALUES (5, 7, 'legacy-attempt', 1.0)")
    conn.commit()
    conn.close()

    db = connection.open_runtime(str(path), {}, auto_migrate=True,
                                 backup_dir=str(tmp_path / "backups"))
    try:
        ddl = db.execute("SELECT sql FROM sqlite_master WHERE name='shop_service_attempts'").fetchone()[0]
        assert "PRIMARY KEY (guild_id, attempt_id)" in ddl
        assert db.execute("SELECT attempt_id FROM shop_service_attempts").fetchone() == ("legacy-attempt",)
        assert migration_runner.apply_pending(db) == ()
        assert db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone() == (18,)
    finally:
        db.close()


# ═══════════════ M25 — backup rotation/scanning ═══════════════

def test_managed_backups_sort_deterministically_by_stamp_then_path(tmp_path):
    a = tmp_path / "clan_brothers_20260101T000000Z_aaaaaaaaaaaa.sqlite"
    b = tmp_path / "clan_brothers_20260101T000000Z_bbbbbbbbbbbb.sqlite"
    c = tmp_path / "clan_brothers_20260102T000000Z_aaaaaaaaaaaa.sqlite"
    for path in (a, b, c):
        path.write_bytes(b"x")
    entries, _total = backup._scan_backup_dir(tmp_path)
    managed = backup._managed_backups(tmp_path, entries)
    assert [path for _stamp, _nonce, path in managed] == [str(a), str(b), str(c)]


def test_same_second_backups_rotate_deterministically(tmp_path):
    destination = tmp_path / "backups"
    destination.mkdir(mode=0o700)
    stamp = "20260101T000000Z"
    # nonce أقصى: أي نسخة جديدة بنفس الثانية سترتب قبلها → مع keep=1 يُرفض الإنشاء
    (destination / f"clan_brothers_{stamp}_ffffffffffff.sqlite").write_bytes(b"")
    source = tmp_path / "synthetic.sqlite"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE synthetic (value TEXT)")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(backup.BackupError, match="immediately rotated"):
        backup.create_rotating_backup(source, destination, keep=1, max_bytes=1024 * 1024, when=when)
    # nonce أدنى: النسخة الجديدة ترتب بعده → مع keep=2 ينجح الإنشاء ويُحتفظ بالاثنين
    (destination / f"clan_brothers_{stamp}_000000000000.sqlite").write_bytes(b"")
    created = backup.create_rotating_backup(source, destination, keep=2, max_bytes=1024 * 1024,
                                            when=when)
    managed = backup._managed_backups(destination, backup._scan_backup_dir(destination)[0])
    managed_paths = [path for _stamp, _nonce, path in managed]
    assert len(managed) == 2
    assert managed == sorted(managed, key=lambda item: (item[0], item[2]))
    assert created in managed_paths
    assert f"clan_brothers_{stamp}_000000000000.sqlite" not in [os.path.basename(p) for p in managed_paths]


def test_scan_backup_dir_skips_unmanaged_odd_entries_but_fails_on_managed(tmp_path):
    source = tmp_path / "synthetic.sqlite"
    destination = tmp_path / "backups"
    with sqlite3.connect(source) as conn:
        conn.execute("CREATE TABLE synthetic (value TEXT)")
    destination.mkdir(mode=0o700)
    (destination / "operator-note.txt").write_text("keep me", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    (destination / "wild-link").symlink_to(outside)

    entries, _total = backup._scan_backup_dir(destination)
    assert all("wild-link" not in path for path, _size in entries)

    # عنصر يحمل اسم نسخة مُدارة لكنه غير آمن → فشل مغلق كما هو
    (destination / "clan_brothers_20260101T000000Z_aaaaaaaaaaaa.sqlite.enc").symlink_to(outside)
    with pytest.raises(backup.BackupError, match="Managed backup entry"):
        backup._scan_backup_dir(destination)


# ═══════════════ M26 — operations lease + transactions ═══════════════

@pytest.fixture
def phase16_db(tmp_path):
    path = tmp_path / "ops.sqlite"
    with sqlite3.connect(path) as conn:
        conn.executescript((Path("migrations") / "phase16_operations_and_ticket_feedback.sql")
                           .read_text(encoding="utf-8"))
        conn.executescript("""
            CREATE TABLE warnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL, reason TEXT NOT NULL, by_id INTEGER NOT NULL,
                created_at REAL NOT NULL);
        """)
    return str(path)


def test_reserved_summary_lease_expires_and_is_reclaimable(phase16_db):
    first = operations.claim_daily_summary(phase16_db, 1, "2030-01-01", created_at=1000.0)
    assert first is not None
    # قبل انتهاء المهلة: بلا استعادة
    assert operations.claim_daily_summary(phase16_db, 1, "2030-01-01", created_at=1000.0 + 299) is None
    # بعد انتهاء المهلة: تُستعاد بمحاولة جديدة
    second = operations.claim_daily_summary(phase16_db, 1, "2030-01-01", created_at=1000.0 + 301)
    assert second is not None and second != first
    # محاولة الإرسال القديمة تفشل عند CAS بعد الاستعادة
    with pytest.raises(operations.SummaryConflict):
        operations.mark_daily_summary_sent(phase16_db, 1, "2030-01-01", first, 900,
                                           updated_at=1000.0 + 302)
    operations.mark_daily_summary_sent(phase16_db, 1, "2030-01-01", second, 901,
                                       updated_at=1000.0 + 303)
    assert operations.read_daily_summary_receipt(phase16_db, 1, "2030-01-01") == "sent"
    assert operations.claim_daily_summary(phase16_db, 1, "2030-01-01", created_at=1000.0 + 304) is None


def test_unknown_summary_state_is_a_permanent_fence(phase16_db):
    attempt = operations.claim_daily_summary(phase16_db, 1, "2030-01-01", created_at=100.0)
    operations.mark_daily_summary_unknown(phase16_db, 1, "2030-01-01", attempt, updated_at=101.0)
    assert operations.claim_daily_summary(phase16_db, 1, "2030-01-01", created_at=10000.0) is None


def test_readonly_open_falls_back_to_read_write_compatibility_path(phase16_db, monkeypatch):
    real_connect = sqlite3.connect

    def flaky_connect(database, *args, **kwargs):
        if isinstance(database, str) and "mode=ro" in database:
            raise sqlite3.OperationalError("unable to open database file")
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(operations.sqlite3, "connect", flaky_connect)
    operations.record_verification(phase16_db, 1, 2, verified_at=100)
    assert operations.read_daily_summary_receipt(phase16_db, 1, "2030-01-01") is None
    summary = operations.read_summary(phase16_db, 1, 90, 110)
    assert summary["verified_new"] == 1


def test_record_anti_nuke_uses_explicit_transaction(phase16_db):
    operations.record_anti_nuke(phase16_db, 1, "mod", created_at=5.0)
    operations.record_anti_nuke(phase16_db, 1, "infra", created_at=6.0)
    with sqlite3.connect(phase16_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM anti_nuke_events").fetchone() == (2,)
    with pytest.raises(ValueError):
        operations.record_anti_nuke(phase16_db, 1, "bogus", created_at=7.0)


# ═══════════════ M16 — delivered-only hourly budget ═══════════════

@pytest.fixture
def member_content_db(tmp_path):
    path = tmp_path / "content.sqlite"
    with sqlite3.connect(path) as conn:
        conn.executescript((Path("migrations") / "phase19_member_content_notifications.sql")
                           .read_text(encoding="utf-8"))
    import safe_source_fetch
    return str(path), str(safe_source_fetch._news_app("cs2"))


def test_reserved_receipts_do_not_consume_the_guild_budget(member_content_db):
    path, external_id = member_content_db
    import member_content_preferences as mcp
    # إصلاح M16 — الدلالة الصحيحة: ميزانية الساعة "للسيرفر" تعُدّ المسلَّم فقط،
    # أما حد المستخدم الفردي فيعُدّ كل المطالبات (حتى غير المسلّمة) لمنع السبام.
    assert mcp.subscribe(path, 1, 2, "cs2", now=500.0) is True
    assert mcp.subscribe(path, 1, 3, "cs2", now=500.0) is True
    # مطالبة محجوزة (غير مسلّمة) للمستخدم 3 لا تمنع المستخدم 2 — ميزانية السيرفر
    # لا تحتسب المحجوز؛ بينما حد المستخدم 3 نفسه يمنع تكرار المطالبة له.
    nonce3 = mcp.claim_notification(path, 1, 3, "cs2", "steam-free", external_id, now=1000.0)
    assert nonce3 is not None
    assert mcp.claim_notification(path, 1, 3, "cs2", "steam-free", external_id,
                                  published_at=None, now=1001.0) is None  # حد المستخدم 3
    nonce2 = mcp.claim_notification(path, 1, 2, "cs2", "steam-free", external_id, now=1000.0)
    assert nonce2 is not None  # المهم: المطالبة المحجوزة للمستخدم 3 لم تسد ميزانية السيرفر
    # ورسالة مسلّمة واحدة للمستخدم 2 تمنع مطالبته التالية (حد المستخدم يعدّ الكل)
    mcp.mark_sent(path, 1, 2, "cs2", "steam-free", external_id, nonce2, 900, now=1001.0)
    assert mcp.claim_notification(path, 1, 2, "cs2", "steamnews-cs2", "123",
                                  published_at=999.0, now=1002.0) is None
    # أما 40 رسالة مسلّمة فتسد ميزانية السيرفر فعليًا (سلوك الحد الأصلي)
    with __import__('sqlite3').connect(path) as conn:
        for i in range(mcp.MAX_PER_GUILD_PER_HOUR):
            conn.execute(
                "INSERT INTO member_content_notification_receipts (guild_id,user_id,game_id,"
                "source,external_id,state,attempt_nonce,message_id,created_at,updated_at) "
                "VALUES (1,?, 'cs2', 'steamnews-cs2', ?, 'sent', ?, ?, 2000, 2000)",
                (900000 + i, f"offer-{i}", f"{i:032x}", 800000 + i))
    assert mcp.list_recipients(path, 1, "cs2", "steamnews-cs2", "987654321",
                               published_at=1999.0, now=2001.0) == []


def test_delivered_receipt_still_blocks_the_hourly_budget(member_content_db):
    path, external_id = member_content_db
    import member_content_preferences as mcp
    assert mcp.subscribe(path, 1, 2, "cs2", now=500.0) is True
    nonce = mcp.claim_notification(path, 1, 2, "cs2", "steam-free", external_id, now=1000.0)
    mcp.mark_sent(path, 1, 2, "cs2", "steam-free", external_id, nonce, 900, now=1001.0)
    # رسالة مُسلّمة خلال الساعة → ميزانية المستخدم (1/ساعة) تمنع الحجز الجديد
    assert mcp.claim_notification(path, 1, 2, "cs2", "steamnews-cs2", "123",
                                  published_at=999.0, now=1002.0) is None


# ═══════════════ L38 — backup CLI taxonomy ═══════════════

def _cli_argv(command="backup"):
    return [command, "--database", "db.sqlite", "--output", "out.enc", "--key", "key.bin"]


def test_cli_error_taxonomy_exit_codes(monkeypatch):
    argv = _cli_argv()

    def raise_(exc):
        def _fn(*_args, **_kwargs):
            raise exc
        return _fn

    with patch.object(encrypted_backup, "load_key_file", return_value=b"k" * 32), \
            patch.object(encrypted_backup, "create_backup", raise_(encrypted_backup.BackupError("boom"))):
        assert backup_cli.main(argv) == 2
    with patch.object(encrypted_backup, "load_key_file", return_value=b"k" * 32), \
            patch.object(encrypted_backup, "create_backup", raise_(ValueError("bad"))):
        assert backup_cli.main(argv) == 3
    with patch.object(encrypted_backup, "load_key_file", return_value=b"k" * 32), \
            patch.object(encrypted_backup, "create_backup", raise_(sqlite3.OperationalError("db"))):
        assert backup_cli.main(argv) == 4
    with patch.object(encrypted_backup, "load_key_file", return_value=b"k" * 32), \
            patch.object(encrypted_backup, "create_backup", raise_(OSError("io"))):
        assert backup_cli.main(argv) == 5
    with patch.object(encrypted_backup, "load_key_file", return_value=b"k" * 32), \
            patch.object(encrypted_backup, "create_backup", raise_(RuntimeError("mystery"))):
        assert backup_cli.main(argv) == 1
