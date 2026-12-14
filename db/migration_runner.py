"""Opt-in, checksum-ledger startup migrations for the checked-in phase SQL files.

The runner uses one short SQLite transaction per file and a checksum ledger. It
refuses untracked migration objects or schema drift instead of guessing what a
legacy database contains. It performs no Discord or other network I/O.

إصلاح بصمة الترحيل: الـ checksum يُحسب على نص SQL بعد إزالة التعليقات (وليس نص
الملف الخام)، فتعديل التعليقات وحده لا يغيّر البصمة أبدًا. ولضمان التوافق مع
سجلات قديمة خُزّنت بصمة ملفها الخام: اختلاف البصمة لا يرفع خطأ فورًا؛ يُرفع فقط
إذا فشل التحقق الحيّ لمخطط الكائنات المطبّقة (_sql_tokens). إذا نجح التحقق الحيّ
تُحدَّث بصمات السجل تلقائيًا في معاملة واحدة (reconciliation) ويُسجَّل تحذير.
"""
from __future__ import annotations

import hashlib
import logging
import math
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import migration_readiness

log = logging.getLogger(__name__)


_SCHEMA_MIGRATIONS_SQL = """CREATE TABLE schema_migrations (
    migration_name TEXT PRIMARY KEY,
    phase INTEGER NOT NULL UNIQUE CHECK (phase > 0),
    checksum TEXT NOT NULL CHECK (length(checksum) = 64),
    applied_at REAL NOT NULL CHECK (applied_at > 0)
)"""
_PHASE_RE = re.compile(r"^phase([1-9][0-9]*)_[a-z0-9_]+\.sql$")
_CHECKSUM_RE = re.compile(r"^[0-9a-f]{64}$")
_BASE_TABLES = """
CREATE TABLE streamers (
    guild_id INTEGER, user_id INTEGER, followers_role_id INTEGER,
    category_id INTEGER, ch_live INTEGER, ch_yt INTEGER, ch_fans INTEGER,
    PRIMARY KEY (guild_id,user_id));
CREATE TABLE streamer_channels (
    guild_id INTEGER, user_id INTEGER, platform TEXT, kind TEXT,
    channel_id INTEGER, active INTEGER,
    PRIMARY KEY (guild_id,user_id,platform,kind));
CREATE TABLE streamer_platform_state (
    guild_id INTEGER, user_id INTEGER, platform TEXT,
    PRIMARY KEY (guild_id,user_id,platform));
"""


class MigrationError(RuntimeError):
    """The migration inventory, ledger, or on-disk schema needs manual review."""


class MigrationApplyError(MigrationError):
    """A migration failed and its transaction was rolled back."""


@dataclass(frozen=True)
class Migration:
    phase: int
    name: str
    sql: str
    statements: tuple[str, ...]
    # بصمة دلالية: sha256 لنص الجمل بعد إزالة التعليقات — تعديل تعليق الملف
    # لا يغيّرها؛ تعديل SQL فعلي يغيّرها ويُكتشف عبر التحقق الحيّ أيضًا.
    checksum: str


def _strip_sql_comments(script: str) -> str:
    """Remove SQL comments while preserving quoted strings and identifiers."""
    output = []
    i = 0
    state = "normal"
    while i < len(script):
        char = script[i]
        following = script[i + 1] if i + 1 < len(script) else ""
        if state == "normal":
            if char == "'":
                state = "single"
                output.append(char)
            elif char == '"':
                state = "double"
                output.append(char)
            elif char == "`":
                state = "backtick"
                output.append(char)
            elif char == "[":
                state = "bracket"
                output.append(char)
            elif char == "-" and following == "-":
                state = "line_comment"
                output.extend("  ")
                i += 1
            elif char == "/" and following == "*":
                state = "block_comment"
                output.extend("  ")
                i += 1
            else:
                output.append(char)
        elif state == "single":
            output.append(char)
            if char == "'":
                if following == "'":
                    output.append(following)
                    i += 1
                else:
                    state = "normal"
        elif state == "double":
            output.append(char)
            if char == '"':
                if following == '"':
                    output.append(following)
                    i += 1
                else:
                    state = "normal"
        elif state == "backtick":
            output.append(char)
            if char == "`":
                if following == "`":
                    output.append(following)
                    i += 1
                else:
                    state = "normal"
        elif state == "bracket":
            output.append(char)
            if char == "]":
                state = "normal"
        elif state == "line_comment":
            if char == "\n":
                output.append(char)
                state = "normal"
        elif state == "block_comment":
            if char == "*" and following == "/":
                output.extend("  ")
                i += 1
                state = "normal"
            elif char == "\n":
                output.append(char)
        i += 1
    return "".join(output)


def _split_statements(script: str) -> tuple[str, ...]:
    """Split a migration with SQLite's parser, including multi-line triggers."""
    statements = []
    pending = ""
    for line in script.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            if _strip_sql_comments(pending).strip().strip(";"):
                statements.append(pending.strip())
            pending = ""
    if _strip_sql_comments(pending).strip():
        raise MigrationError("Migration contains an incomplete SQL statement")
    if not statements:
        raise MigrationError("Migration contains no SQL statements")
    return tuple(statements)


def load_migrations(directory=None) -> tuple[Migration, ...]:
    """Load the audited inventory in numeric order; phase gaps are intentional."""
    directory = Path(directory) if directory is not None else Path(__file__).resolve().parents[1] / "migrations"
    try:
        names = migration_readiness.validate_migration_inventory(directory)
    except (OSError, RuntimeError) as exc:
        raise MigrationError("Migration inventory is incomplete or unrecognized") from exc
    result = []
    for name in names:
        match = _PHASE_RE.fullmatch(name)
        if match is None:
            raise MigrationError(f"Invalid migration filename: {name}")
        try:
            sql = (directory / name).read_text(encoding="utf-8")
            statements = _split_statements(sql)
        except (OSError, UnicodeError) as exc:
            raise MigrationError(f"Could not read migration: {name}") from exc
        # بصمة دلالية على الجمل بعد إزالة التعليقات: تعديل تعليقات الملف وحده
        # (كتنظيف نص "backup-first" القديم) لا يكسر سجلات قواعد مطبّقة سابقًا.
        canonical = "\n;\n".join(
            _strip_sql_comments(statement).strip().strip(";") for statement in statements)
        result.append(Migration(
            phase=int(match.group(1)), name=name, sql=sql, statements=statements,
            checksum=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        ))
    return tuple(result)


def _object_rows(db):
    names = tuple(migration_readiness._OBJECTS)
    rows = db.execute(
        "SELECT name, type, sql FROM sqlite_master WHERE name COLLATE NOCASE IN (" +  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
        ",".join("?" for _ in names) + ")", names,
    ).fetchall()
    return {name: (kind, sql) for name, kind, sql in rows}


def has_any_migration_object(db) -> bool:
    """True when any migration-owned object already exists in the database.

    Used by the runtime opener to distinguish a fresh/pre-phase install (safe to
    bootstrap the full audited phase schema) from a legacy or partially-migrated
    database (must stay on the explicit opt-in path).
    """
    return bool(_object_rows(db))


def pending_names(db, directory=None) -> tuple[str, ...]:
    """Migration files not yet recorded in the ledger (read-only check).

    قراءة بلا كتابة: تُعيد أسماء ملفات الترحيل غير المسجّلة بعد في السجل.
    سجل غائب = كل الملفات معلقة. (استخدامها القديم كقرار نسخ احتياطي أُلغي —
    قرار المالك النهائي: صفر نسخ على القرص.)
    """
    migrations = load_migrations(directory)
    has_ledger = db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone()
    if has_ledger is None:
        return tuple(migration.name for migration in migrations)
    recorded = {row[0] for row in db.execute("SELECT migration_name FROM schema_migrations")}
    return tuple(migration.name for migration in migrations if migration.name not in recorded)


def _expected_objects_by_migration(migrations, directory=None):
    """Determine each phase's created objects using an offline synthetic base.

    إصلاح L36/M24: يعيد أيضًا لقطة المخطط التراكمي بعد كل مرحلة (snapshots) كي
    يقارن التحقق أثناء التطبيق بالحالة المتوقعة "حتى هذه المرحلة"، لا بالمخطط
    النهائي؛ إعادة البناء في phase20 تغيّر DDL كائن سبق إنشاؤه، والمقارنة النهائية
    المبكرة كانت ستُفشل خطأً بعد تطبيق مرحلة 19 وقبل مرحلة 20.
    """
    directory = Path(directory) if directory is not None else Path(__file__).resolve().parents[1] / "migrations"
    objects = {}
    snapshots = {}
    try:
        with closing(sqlite3.connect(":memory:")) as stage:
            stage.executescript(_BASE_TABLES)
            for migration in migrations:
                before = {
                    row[0] for row in stage.execute(
                        "SELECT name FROM sqlite_master WHERE sql IS NOT NULL")
                }
                for statement in migration.statements:
                    stage.execute(statement)
                after = {
                    row[0] for row in stage.execute(
                        "SELECT name FROM sqlite_master WHERE sql IS NOT NULL")
                }
                objects[migration.name] = (after - before) & set(migration_readiness._OBJECTS)
                snapshots[migration.name] = {
                    row[0]: (row[1], row[2]) for row in stage.execute(
                        "SELECT name, type, sql FROM sqlite_master WHERE sql IS NOT NULL")
                    if row[0] not in migration_readiness._BASE_OBJECTS
                    and row[0] not in migration_readiness._SQLITE_INTERNAL_OBJECTS
                }
    except sqlite3.Error as exc:
        raise MigrationError("Migration SQL failed in the synthetic inventory check") from exc
    expected = migration_readiness._proposed_schema(directory)
    created = set().union(*objects.values()) if objects else set()
    if created != set(expected):
        raise MigrationError("Migration object ownership does not match the audited inventory")
    return objects, expected, snapshots


def _cumulative_snapshot(recorded, migrations, snapshots):
    """Stage schema expected after the recorded (ordered) prefix of migrations."""
    last = next((migration.name for migration in reversed(migrations)
                 if migration.name in recorded), None)
    return {} if last is None else snapshots[last]


def _ledger_sql(db):
    row = db.execute(
        "SELECT name, type, sql FROM sqlite_master WHERE name COLLATE NOCASE='schema_migrations'").fetchone()
    if row is None:
        return None
    name, kind, sql = row
    if name != "schema_migrations" or kind != "table" or sql != _SCHEMA_MIGRATIONS_SQL:
        raise MigrationError("schema_migrations has an unexpected schema; manual review required")
    return sql


def _create_ledger(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute(_SCHEMA_MIGRATIONS_SQL)
        db.commit()
    except BaseException:
        if db.in_transaction:
            db.rollback()
        raise


def _recorded_rows(db, migrations):
    """Read the ledger; return (recorded, stale_checksum_names).

    إصلاح بصمة الترحيل: اختلاف checksum بصيغة سليمة لا يرفع خطأ فورًا — قد يكون
    مجرد إعادة حساب البصمة (خام قديم مقابل دلالي جديد). تُعاد الأسماء المختلفة
    ليقرر apply_pending بعد التحقق الحيّ من المخطط: نجاح التحقق = تحديث بصمات
    السجل (self-heal)، وفشله = خطأ انحراف حقيقي مغلق كما هو. الميتاداتا الأخرى
    (مرحلة/ترتيب/وقت/صيغة البصمة) تبقى فحصًا صارمًا يرفع خطأ فورًا.
    """
    by_name = {migration.name: migration for migration in migrations}
    rows = db.execute(
        "SELECT migration_name, phase, checksum, applied_at FROM schema_migrations")
    recorded = {}
    stale_checksums = []
    for name, phase, checksum, applied_at in rows.fetchall():
        migration = by_name.get(name) if isinstance(name, str) else None
        if migration is None:
            raise MigrationError("schema_migrations contains an unknown migration")
        if (type(phase) is not int or phase != migration.phase
                or not isinstance(checksum, str) or not _CHECKSUM_RE.fullmatch(checksum)
                or type(applied_at) not in (int, float) or not math.isfinite(applied_at)
                or applied_at <= 0):
            raise MigrationError(f"Migration ledger metadata mismatch: {name}")
        if checksum != migration.checksum:
            stale_checksums.append(name)
        recorded[name] = (phase, checksum)
    names = [migration.name for migration in migrations]
    recorded_names = [name for name in names if name in recorded]
    if names[:len(recorded_names)] != recorded_names:
        raise MigrationError("Applied migrations are not an ordered inventory prefix")
    return recorded, tuple(stale_checksums)


def _reconcile_ledger_checksums(db, migrations, stale_names):
    """Refresh stale ledger checksums after live-schema validation succeeded.

    التسوية تِتم في معاملة BEGIN IMMEDIATE واحدة، وبعد أن أثبت التحقق الحيّ أن
    كل كائن مطبق يطابق اقتراح الملف الحالي على مستوى الرموز (التعليقات والمسافات
    غير مؤثرة). فشل الصف أو اختفاؤه وسط التسوية يُرجع كل شيء ويرفع خطأ مغلق.
    """
    by_name = {migration.name: migration for migration in migrations}
    db.execute("BEGIN IMMEDIATE")
    try:
        for name in stale_names:
            cursor = db.execute(
                "UPDATE schema_migrations SET checksum=? WHERE migration_name=?",
                (by_name[name].checksum, name))
            if cursor.rowcount != 1:
                raise MigrationError(
                    f"Ledger row vanished during checksum reconciliation: {name}")
        db.commit()
    except BaseException:
        if db.in_transaction:
            db.rollback()
        raise
    log.warning(
        "Migration ledger checksums reconciled after live-schema verification: %s",
        ", ".join(sorted(stale_names)))


def _validate_applied_objects(db, migrations, recorded, object_map, expected):
    """Compare live objects with the cumulative stage expectation for ``recorded``.

    إصلاح M24: مقارنة الأسماء غير حساسة لحالة الأحرف (بحث sqlite_master نفسه
    COLLATE NOCASE)، ومقارنة الـ DDL تتم عبر تدفقات الرموز (_sql_tokens) بدل
    مساواة النص الخام، كي لا يُفشل الإقلاع بسبب فروق مسافات/تعليقات فقط بين
    المطبَّق والمقترح. أنواع الكائنات وبنية كل كائن يظلان مفحوصَين بالكامل.
    """
    required = set().union(*(object_map[name] for name in recorded)) if recorded else set()
    actual = _object_rows(db)
    actual_ci = {name.casefold(): (kind, sql) for name, (kind, sql) in actual.items()}
    required_ci = {name.casefold(): name for name in required}
    if set(actual_ci) != set(required_ci):
        extra = sorted(set(actual_ci) - set(required_ci))
        missing = sorted(set(required_ci) - set(actual_ci))
        raise MigrationError(
            f"Migration schema drift: untracked objects={extra}, missing applied objects={missing}")
    for folded, name in required_ci.items():
        kind, sql = actual_ci[folded]
        if kind != expected[name][0]:
            raise MigrationError(f"Applied object type differs from its migration proposal: {name}")
        if migration_readiness._sql_tokens(sql) != migration_readiness._sql_tokens(expected[name][1]):
            raise MigrationError(f"Applied object differs from its migration proposal: {name}")


def apply_pending(db, directory=None) -> tuple[str, ...]:
    """Apply every pending phase SQL file in its own atomic transaction.

    Existing migration objects without a checksum ledger are treated as legacy
    state and block automatic startup; this runner never guesses/adopts them.
    """
    migrations = load_migrations(directory)
    object_map, expected, snapshots = _expected_objects_by_migration(migrations, directory)
    if _ledger_sql(db) is None:
        orphans = _object_rows(db)
        if orphans:
            # فشل مغلق كما هو: كائنات مراحل بلا سجل لا تُتبنّى تلقائيًا أبدًا،
            # لكن الرسالة تذكر الكائنات بالاسم وخطوة المعالجة الموثقة.
            raise MigrationError(
                "Migration-created objects exist without schema_migrations; automatic "
                f"adoption is refused. Untracked objects={sorted(orphans)!r}. Remediation: "
                "after manual review of every "
                "object (compare each DDL with migration_readiness.inspect), record the "
                "audited inventory in schema_migrations with operator approval.")
        _create_ledger(db)
    recorded, stale_checksums = _recorded_rows(db, migrations)
    stage_expected = _cumulative_snapshot(recorded, migrations, snapshots)
    # التحقق الحيّ يسبق أي تسوية: انحراف المخطط يرفع الخطأ الأصلي مغلقًا، ولا
    # تُحدّث بصمات السجل إلا بعد إثبات تطابق الكائنات المطبقة مع الملفات الحالية.
    _validate_applied_objects(db, migrations, recorded, object_map, stage_expected)
    if stale_checksums:
        _reconcile_ledger_checksums(db, migrations, stale_checksums)

    applied = []
    for migration in migrations:
        if migration.name in recorded:
            continue
        now = time.time()
        if not math.isfinite(now) or now <= 0:
            raise MigrationError("System clock is outside the migration timestamp range")
        db.execute("BEGIN IMMEDIATE")
        try:
            for statement in migration.statements:
                db.execute(statement)
            db.execute(
                "INSERT INTO schema_migrations (migration_name, phase, checksum, applied_at) "
                "VALUES (?, ?, ?, ?)",
                (migration.name, migration.phase, migration.checksum, now),
            )
            db.commit()
        except BaseException as exc:
            if db.in_transaction:
                db.rollback()
            raise MigrationApplyError(f"Migration transaction rolled back: {migration.name}") from exc
        recorded[migration.name] = (migration.phase, migration.checksum)
        stage_expected = snapshots[migration.name]
        _validate_applied_objects(db, migrations, recorded, object_map, stage_expected)
        applied.append(migration.name)
    return tuple(applied)


__all__ = [
    "Migration", "MigrationError", "MigrationApplyError", "load_migrations", "apply_pending",
]
