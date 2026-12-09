"""Startup migration tests use only synthetic SQLite databases and temporary backups."""
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from db import connection, migration_runner
import migration_readiness


_EXPECTED_PHASES = [1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 14, 15, 16, 18, 19, 20, 21]


def test_opt_in_startup_migrates_the_complete_ordered_inventory_idempotently():
    db = connection.open_runtime(":memory:", {}, auto_migrate=True)
    try:
        names = migration_readiness.validate_migration_inventory()
        rows = db.execute(
            "SELECT migration_name, phase, checksum FROM schema_migrations ORDER BY phase").fetchall()
        assert [row[0] for row in rows] == list(names)
        assert [row[1] for row in rows] == _EXPECTED_PHASES
        assert all(len(row[2]) == 64 for row in rows)
        assert not any(name.startswith("phase10_") for name in names)
        assert not (Path(migration_readiness.__file__).parent / "migrations" /
                    "phase10_missing.sql").exists()
        assert len(migration_readiness._proposed_schema()) == 51
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert migration_runner.apply_pending(db) == ()
        assert db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone() == (19,)
    finally:
        db.close()


def test_existing_database_is_backed_up_before_startup_bootstrap_and_migrations(tmp_path):
    database = str(tmp_path / "runtime.sqlite")
    db = connection.open_shared(database)
    db.execute("CREATE TABLE startup_sentinel (value TEXT NOT NULL)")
    db.execute("INSERT INTO startup_sentinel VALUES ('before-migration')")
    db.commit()
    db.close()

    backup_dir = tmp_path / "migration-backups"
    db = connection.open_runtime(
        database, {}, auto_migrate=True, backup_dir=backup_dir,
        backup_max_bytes=16 * 1024 * 1024, backup_total_max_bytes=20 * 1024 * 1024,
    )
    try:
        backups = list(backup_dir.glob("clan_brothers_*.sqlite"))
        assert len(backups) == 1
        with sqlite3.connect(backups[0]) as snapshot:
            assert snapshot.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert snapshot.execute("SELECT value FROM startup_sentinel").fetchall() == [
                ("before-migration",)]
            assert snapshot.execute(
                "SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone() is None
            assert snapshot.execute(
                "SELECT 1 FROM sqlite_master WHERE name='temp_voice_delete_intents'").fetchone() is None
            assert snapshot.execute(
                "SELECT 1 FROM sqlite_master WHERE name='member_content_subscriptions'").fetchone() is None
            assert snapshot.execute(
                "SELECT 1 FROM sqlite_master WHERE name='guild_cfg'").fetchone() is None
        assert db.execute("SELECT value FROM startup_sentinel").fetchall() == [("before-migration",)]
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='guild_cfg'").fetchone() is not None
        assert db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone() == (19,)
    finally:
        db.close()


def test_default_startup_bootstraps_the_complete_phase_schema_without_opt_in():
    # إصلاح C3/C4: التثبيت الافتراضي (بلا AUTO_MIGRATIONS_ENABLED) كان يترك جداول
    # الاقتصاد والمحتوى غائبة فتُفشل /daily و/gift ومسار المحتوى بـ"no such table".
    # الآن الإقلاع يكمل المخطط المدقق كاملًا على القاعدة الجديدة ويكتب السجل.
    db = connection.open_runtime(":memory:", {}, auto_migrate=False)
    try:
        names = migration_readiness.validate_migration_inventory()
        rows = db.execute(
            "SELECT migration_name, phase FROM schema_migrations ORDER BY phase").fetchall()
        assert [row[0] for row in rows] == list(names)
        assert [row[1] for row in rows] == _EXPECTED_PHASES
        for table in ("xp_wipe_epochs", "gift_transfers", "cosmetic_purchase_receipts",
                      "anti_nuke_events", "ticket_lifecycle", "content_outbox",
                      "guild_content_settings", "member_content_subscriptions"):
            assert db.execute(
                "SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone() is not None
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        # إعادة الفتح على نفس القاعدة لا تعيد التطبيق ولا تنتج انجرافًا
        assert migration_runner.apply_pending(db) == ()
    finally:
        db.close()


def test_opt_out_flag_disables_phase_bootstrap_and_keeps_legacy_path(tmp_path):
    database = str(tmp_path / "runtime.sqlite")
    db = connection.open_runtime(database, {}, bootstrap_phase_schema=False)
    db.close()
    db = connection.open_runtime(database, {}, bootstrap_phase_schema=False)
    try:
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone() is None
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='temp_voice_delete_intents'").fetchone() is None
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='member_content_subscriptions'").fetchone() is None
        # قاعدة قديمة تملك كائن phase واحد تبقى على المسار الصريح (فشل مغلق كما هو)
    finally:
        db.close()


def test_untracked_migration_objects_block_adoption_without_creating_a_ledger():
    db = connection.open_shared(":memory:")
    try:
        db.execute("CREATE TABLE panel_publish_attempts (id INTEGER)")
        with pytest.raises(migration_runner.MigrationError, match="without schema_migrations"):
            migration_runner.apply_pending(db)
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone() is None
        assert db.execute("SELECT COUNT(*) FROM panel_publish_attempts").fetchone() == (0,)
    finally:
        db.close()


def test_checksum_drift_in_an_applied_migration_stops_startup():
    db = connection.open_runtime(":memory:", {}, auto_migrate=True)
    try:
        db.execute(
            "UPDATE schema_migrations SET checksum=? WHERE migration_name=?",
            ("0" * 64, "phase1_panel_publish_attempts.sql"),
        )
        db.commit()
        with pytest.raises(migration_runner.MigrationError, match="checksum"):
            migration_runner.apply_pending(db)
    finally:
        db.close()


def test_failed_migration_statement_rolls_back_ddl_and_ledger_receipt():
    db = connection.open_shared(":memory:")
    migration = migration_runner.Migration(
        phase=1,
        name="phase1_panel_publish_attempts.sql",
        sql="CREATE TABLE atomic_probe (value INTEGER); THIS IS NOT SQL;",
        statements=("CREATE TABLE atomic_probe (value INTEGER);", "THIS IS NOT SQL;"),
        checksum="a" * 64,
    )
    try:
        with (patch.object(migration_runner, "load_migrations", return_value=(migration,)),
              patch.object(migration_runner, "_expected_objects_by_migration",
                           return_value=({migration.name: set()}, {}, {})),
              pytest.raises(migration_runner.MigrationApplyError, match="rolled back")):
            migration_runner.apply_pending(db)
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='atomic_probe'").fetchone() is None
        assert db.execute("SELECT COUNT(*) FROM schema_migrations").fetchone() == (0,)
        assert not db.in_transaction
    finally:
        db.close()


def test_existing_database_backup_failure_prevents_all_startup_migrations(tmp_path):
    database = str(tmp_path / "runtime.sqlite")
    db = connection.open_shared(database)
    db.execute("CREATE TABLE startup_sentinel (value TEXT)")
    db.commit()
    db.close()
    backup_target = tmp_path / "not-a-directory"
    backup_target.write_text("synthetic fixture", encoding="utf-8")

    with pytest.raises(OSError):
        connection.open_runtime(
            database, {}, auto_migrate=True, backup_dir=backup_target,
            backup_max_bytes=16 * 1024 * 1024, backup_total_max_bytes=20 * 1024 * 1024,
        )
    with sqlite3.connect(database) as db:
        assert db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone() is None
        assert db.execute("SELECT COUNT(*) FROM startup_sentinel").fetchone() == (0,)
