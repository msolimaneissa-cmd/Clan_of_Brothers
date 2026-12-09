"""Shared legacy SQLite connection with bounded cache and serialized access."""
import asyncio
import logging
import os
import sqlite3
import threading
import time


DatabaseError = sqlite3.Error
IntegrityError = sqlite3.IntegrityError

_LOGGER = logging.getLogger(__name__)

# إصلاح H23: انتظار القفل محدود الآن كي لا يجمّد تسريب قفل واحد البوت للأبد.
_LOCK_TIMEOUT_SECONDS = 30.0
_LOCK_WARN_SECONDS = 5.0


class LockedTimeout(sqlite3.OperationalError):
    """A serialized DB operation waited too long for the shared connection lock.

    Subclasses sqlite3.OperationalError so existing ``except sqlite3.Error``
    handlers treat it like any other busy/locked database condition.
    """


def _acquire_bounded(lock):
    """Acquire an RLock with a hard timeout; warn after a slow wait; never hang forever."""
    deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
    if lock.acquire(timeout=_LOCK_WARN_SECONDS):
        return
    _LOGGER.warning(
        "SQLite shared lock busy for more than %.0fs; still waiting (hard timeout %.0fs)",
        _LOCK_WARN_SECONDS, _LOCK_TIMEOUT_SECONDS)
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not lock.acquire(timeout=remaining):
        raise LockedTimeout(
            f"Shared SQLite lock wait exceeded {_LOCK_TIMEOUT_SECONDS:g}s; "
            "a transaction may have leaked without commit/rollback")


class _SerializedCursor(sqlite3.Cursor):
    """Route cursor statements and result reads through the connection lock."""

    def execute(self, sql, parameters=()):
        return self.connection._run_serialized(super().execute, sql, parameters)

    def executemany(self, sql, parameters):
        return self.connection._run_serialized(super().executemany, sql, parameters)

    def executescript(self, sql_script):
        return self.connection._run_serialized(super().executescript, sql_script)

    def fetchone(self):
        return self.connection._run_serialized(super().fetchone)

    def fetchmany(self, size=None):
        if size is None:
            return self.connection._run_serialized(super().fetchmany)
        return self.connection._run_serialized(super().fetchmany, size)

    def fetchall(self):
        return self.connection._run_serialized(super().fetchall)

    def __next__(self):
        return self.connection._run_serialized(super().__next__)

    def close(self):
        return self.connection._run_serialized(super().close)


class SharedConnection(sqlite3.Connection):
    """Serialize operations and hold the lock for each write transaction.

    The bot's legacy connection is synchronous on the event loop. The lock also
    protects it if a bounded synchronous callback is run with ``asyncio.to_thread``:
    after a transaction starts, the worker that opened it retains the lock until
    commit/rollback, so a second thread cannot issue a nested ``BEGIN`` or commit
    someone else's transaction. Offloaded callbacks must finish their transaction
    on the same worker thread; use ``run_serialized_async`` for that contract.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._operation_lock = threading.RLock()
        self._transaction_owner = None
        # حدّ معروف: هذا القفل يغطي هذا الاتصال فقط. الوحدات التي تفتح اتصالات
        # قصيرة العمر مستقلة (db/xp.py connect() المستخدم أيضًا من db/gifts.py
        # و db/daily.py و db/maintenance.py) لا تدخل هنا؛ التزامن بين المسارين
        # يتوقف على قفل كتابة SQLite مع busy_timeout=15000 على الاتصالين.

    def _transaction_open(self):
        try:
            return self.in_transaction
        except sqlite3.Error:
            return False

    def _run_serialized(self, operation, *args):
        owner = threading.get_ident()
        acquired = self._transaction_owner != owner
        if acquired:
            _acquire_bounded(self._operation_lock)
        try:
            return operation(*args)
        finally:
            transaction_open = self._transaction_open()
            if transaction_open:
                if self._transaction_owner is None:
                    self._transaction_owner = owner
                elif self._transaction_owner != owner:
                    # This should be impossible while the lock is held. Keep the
                    # invariant explicit rather than releasing another thread's lock.
                    if acquired:
                        self._operation_lock.release()
                    raise sqlite3.ProgrammingError("Shared SQLite transaction owner changed")
            else:
                if self._transaction_owner == owner:
                    self._transaction_owner = None
                    self._operation_lock.release()
                if acquired:
                    self._operation_lock.release()

    def cursor(self, factory=None):
        if factory not in (None, _SerializedCursor):
            raise TypeError("SharedConnection requires its serialized cursor factory")
        return self._run_serialized(super().cursor, _SerializedCursor)

    def execute(self, sql, parameters=()):
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql, parameters):
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql_script):
        return self.cursor().executescript(sql_script)

    def commit(self):
        return self._run_serialized(super().commit)

    def rollback(self):
        return self._run_serialized(super().rollback)

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

    def close(self):
        owner = threading.get_ident()
        _acquire_bounded(self._operation_lock)
        try:
            if self._transaction_owner == owner:
                self.rollback()
            return super().close()
        finally:
            self._operation_lock.release()


def run_serialized(db, operation, *args, **kwargs):
    """Run a complete shared-connection callback under one process-local lock.

    A callback may use explicit transactions but must close them before returning.
    Exceptions roll back a transaction opened by the callback before the lock is
    released. This helper is intended for synchronous database work only.
    """
    if not isinstance(db, SharedConnection):
        raise TypeError("A SharedConnection is required for serialized access")
    _acquire_bounded(db._operation_lock)
    try:
        owner = threading.get_ident()
        if db._transaction_owner == owner:
            raise sqlite3.ProgrammingError(
                "Finish the current SQLite transaction before starting a serialized callback")
        try:
            result = operation(db, *args, **kwargs)
        except BaseException:
            if db._transaction_owner == owner and db._transaction_open():
                db.rollback()
            raise
        if db._transaction_owner == owner and db._transaction_open():
            db.rollback()
            raise sqlite3.ProgrammingError("Shared DB callback left a transaction open")
        return result
    finally:
        db._operation_lock.release()


async def run_serialized_async(db, operation, *args, **kwargs):
    """Offload one complete callback without splitting its transaction across threads."""
    if not isinstance(db, SharedConnection):
        raise TypeError("A SharedConnection is required for serialized access")
    if db._transaction_owner == threading.get_ident():
        raise sqlite3.ProgrammingError(
            "Do not offload the shared DB while the event-loop thread owns a transaction")
    return await asyncio.to_thread(run_serialized, db, operation, *args, **kwargs)


def open_shared(path):
    """Open the legacy shared connection with a 2 MiB SQLite page-cache limit."""
    db = sqlite3.connect(
        path, timeout=15.0, check_same_thread=False, factory=SharedConnection)
    try:
        db.execute("PRAGMA cache_size=-2000")
    except BaseException:
        db.close()
        raise
    return db


def open_runtime(path, platform_meta, *, auto_migrate=False, backup_dir=None,
                 backup_keep=2, backup_max_bytes=8 * 1024 * 1024,
                 backup_total_max_bytes=20 * 1024 * 1024, backup_encryption_key=None,
                 bootstrap_phase_schema=True):
    """Open the runtime DB, optionally backing up before the opt-in SQL runner.

    ``auto_migrate`` is deliberately explicit and defaults off. If enabled, an
    existing non-empty database must be snapshotted before even the application
    bootstrap runs; a backup failure prevents startup and all schema changes.

    ``bootstrap_phase_schema`` (C3/C4 fix) completes a fresh/pre-phase install to
    the full audited phase schema (economy, content, tickets, anti-nuke, ...).
    It only fires when the database owns none of the migration objects yet, so
    legacy or partially-migrated databases keep the explicit opt-in behavior.
    All phase SQL is additive (CREATE ... IF NOT EXISTS / indexes / triggers).
    """
    from db import schema

    if type(auto_migrate) is not bool:
        raise TypeError("auto_migrate must be a bool")
    if type(bootstrap_phase_schema) is not bool:
        raise TypeError("bootstrap_phase_schema must be a bool")
    path = os.fspath(path)
    existed = path != ":memory:" and os.path.exists(path) and os.path.getsize(path) > 0
    db = open_shared(path)
    try:
        from db import migration_runner
        if auto_migrate and existed:
            # إصلاح C5: النسخة قبل المigrations تُؤخذ فقط عندما توجد migrations معلقة فعليًا؛
            # قاعدة مكمل المخطط لا تُمنع من الإقلاع بسبب امتلاء حصة النسخ.
            pending = migration_runner.pending_names(db)
            if pending:
                if not backup_dir:
                    raise ValueError("An explicit migration backup directory is required")
                from db import backup as db_backup

                db_backup.create_rotating_backup(
                    path, backup_dir, keep=backup_keep, max_bytes=backup_max_bytes,
                    total_max_bytes=backup_total_max_bytes,
                    encryption_key=backup_encryption_key,
                )

        schema.initialize_schema(db, platform_meta)
        if auto_migrate:
            migration_runner.apply_pending(db)
        elif bootstrap_phase_schema and not migration_runner.has_any_migration_object(db):
            # إصلاح C3/C4: التثبيت الافتراضي كان يترك جداول الاقتصاد والمحتوى غائبة
            # (‎/daily يفشل بـ"no such table")؛ الآن الإقلاع يكمل المخطط المدقق كاملًا
            # على القواعد الجديدة فقط، ويكتب سجل schema_migrations كي يظل المشغّل متسقًا.
            migration_runner.apply_pending(db)
    except BaseException:
        db.close()
        raise
    return db


def checkpoint_and_close(db):
    """Preserve shutdown ordering; checkpoint must not run inside a write transaction."""
    if isinstance(db, SharedConnection):
        _acquire_bounded(db._operation_lock)
        try:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.commit()
            db.close()
        finally:
            db._operation_lock.release()
        return
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.commit()
    db.close()
