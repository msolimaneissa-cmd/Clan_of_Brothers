"""Opt-in, checksum-ledger startup migrations for the checked-in phase SQL files.

The runner uses one short SQLite transaction per file and a checksum ledger. It
refuses untracked migration objects or schema drift instead of guessing what a
legacy database contains. It performs no Discord or other network I/O.
"""
from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import migration_readiness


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
        result.append(Migration(
            phase=int(match.group(1)), name=name, sql=sql, statements=statements,
            checksum=hashlib.sha256(sql.encode("utf-8")).hexdigest(),
        ))
    return tuple(result)


def _object_rows(db):
    names = tuple(migration_readiness._OBJECTS)
    rows = db.execute(
        "SELECT name, type, sql FROM sqlite_master WHERE name COLLATE NOCASE IN (" +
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

    إصلاح C5: يُستخدم لاتخاذ قرار النسخ الاحتياطي قبل المigrations — لا نسخة
    قبل المigrations إلا إذا وُجدت migrations معلقة فعليًا، كي لا تمنع حصة النسخ
    الممتلئة إقلاع قاعدة مطبَّق عليها كل شيء بالفعل. سجل غائب = كل الملفات معلقة.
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


# Only these reviewed comment-only revisions are equivalent.  Require BOTH the
# exact historical digest in the ledger and the exact current file digest; do
# not normalize arbitrary SQL or update existing ledgers automatically.
_COMMENT_ONLY_CHECKSUMS = {
    'phase11_dynamic_news.sql': (
        '0775aa869953a1d432af576455d22bf275bd0be4782b0ce879b50fb28fb19ef2',
        'e95c76ab19c8cf2ea84a2e39367ae096ab7b13108982323828171a3411105653'),
    'phase12_shop_control.sql': (
        '9ad6ffff495b83b7fb2eb4d5856296589ff94fde04eb38d05d3d741aa8fc736d',
        '68c191cd50a66b4772da2f4cc1bc4faf689b12c3d2c62508d6e0ac88be158ff2'),
    'phase13_admin_reconciliation.sql': (
        '8f1a6107d27113404a7e9e1d1d6bb6177908fbf3722d93a393fbb80b79ebb77d',
        'f31abe21e879fc76c24ad4a28f7ebf10e6dcf41bbc55f7a809e25631d3be1b39'),
    'phase14_legacy_effect_intents.sql': (
        '260fdfc076e8845057a4577dfddf1f072d0c1510ed5d300890caff00c6b5005d',
        'cb07a0cc25023e5fa745ba3eaa36751a638f8ac2019741f126ebdbe83291fa18'),
    'phase15_streamer_effect_intents.sql': (
        '7ff731f73ca1df675c119b2ec6db34855ddf12a92e70056ad101cfbe5757c98f',
        '8572114824f046501da450d14e6baf945a1860b6f8af644740c23e819a075019'),
    'phase16_operations_and_ticket_feedback.sql': (
        '02fcbf1f8a1ecb5376d5afa0219252b645d3ed31391d44efc6a0fc642984c150',
        '7ad7be04cc75e080260010723c9e2f455abcad4f03607b3ece0313037d97fad3'),
    'phase18_temp_voice_delete_intents.sql': (
        '99b136513976905655d380a597e3cd21c7a536926e3354f50221af56cf71187b',
        '547aec937126186ee11233bd74f22f01a25cd252a417cdcb0e46099940cd276e'),
    'phase19_member_content_notifications.sql': (
        '751b6fa905482b49fa2971e52b874552b3a7062248f09e1c0d92f89aaf1a7ef6',
        'ff145179c71d2519d7d0d1fc92e65e4a8f00501ab9ea48c87bef1393a3c7e54a'),
    'phase1_panel_publish_attempts.sql': (
        'f12dba0fcfc42bb388b19a362ec1c4fdd8b60658eb3d6744e6c6cea435e5a584',
        'be273da7a3cfd8c9874dd4d86eddd69e01d5ac64d0afb4399a298dcf7eb02de5'),
    'phase20_shop_service_attempts_key.sql': (
        '513c5fa74e20e53281cdc5629225a91e62e202798d9f6b5b7d6a2c7aae169907',
        '9bde2d8ae27cf47fd5085b2aa206077427caabddbff6732c3c6f0760591b7eff'),
    'phase21_room_reservations_multi_team.sql': (
        '32f05d350498c0219e9dcc40b1285ac7be237a87e7743fa73acb54b7a2c63bc9',
        '777bf8d3a932cf75fec8ba47c6c45d1881c18e3e3ab83e4714f981e3da8161d2'),
    'phase2_room_reservations.sql': (
        '49c553b7d9fbef9d0ebf78dcb358b6e0d43d673e76c0ba39c23a757bf521bce2',
        '8040dd2d723c0bef86d77a893b82bdd2a4eebd740495c5c8eeae7f3d51978d45'),
    'phase3_content_outbox.sql': (
        'a460113d280fbad01a2f65b416d51217cc9b47d1bca6c672f3f7250d124fd89b',
        '1c097f1cce0237bec5cb24547b1006dc3cde7b40915d47009afc719aba97a14e'),
    'phase4_content_settings.sql': (
        '4ffd9b8b4f5a0376bbd125ad35a62a83834986c3b067c3e65815c5597f552434',
        '60c64812e18ca6dec56254e8bb2847e90f11937358c2fda9468be0d1398e7045'),
    'phase5_content_game_preferences.sql': (
        'b7a596c70b2a996e8b1e727cb31bdd5fa955ced8ab3f7664288abd992c64c678',
        'eeeca7a8b1746a148eea543015ec97499c7cae457c66b54925e0546fa09fd90b'),
    'phase6_gift_transfers.sql': (
        '3d7f84b39de443e75fdf563cd3e7118420238c9d9e6768b5b39f899a90f0c481',
        '395ed95bccfe9e0902038fe85eceba9c2349c74da153c4216085fe5f7e3b9edd'),
    'phase7_xp_receipts_and_epoch.sql': (
        '82ea923b7238b537bc7f58f03716cc4e449470ccac633f06558762827797e269',
        'e892b8383fda538d730e4d82a6884f6fe57766d4a5374abeeb616851107270aa'),
    'phase8_room_recovery.sql': (
        '16065187bde31eda812c9f9166b7dfd38c58d4736f7054bc04fbc001a61dbd45',
        '82d59d1423263ff546acde83cc8de86af8ed7d22de80715d2fc579a9317f3197'),
    'phase9_room_cleanup_lfg.sql': (
        '54626d7472b3a6fa2f691e2b19ce77a416ee9ca1ef3e3f9d75c5745307cf940e',
        '8a8a2681f87b0fb182f61dec52a60eddca51f35621370b3e2d880634ce8c820c'),
}


def _checksum_matches(name, recorded, current):
    if recorded == current:
        return True
    return _COMMENT_ONLY_CHECKSUMS.get(name) == (recorded, current)


def _recorded_rows(db, migrations):
    by_name = {migration.name: migration for migration in migrations}
    rows = db.execute(
        "SELECT migration_name, phase, checksum, applied_at FROM schema_migrations")
    recorded = {}
    for name, phase, checksum, applied_at in rows.fetchall():
        migration = by_name.get(name) if isinstance(name, str) else None
        if migration is None:
            raise MigrationError("schema_migrations contains an unknown migration")
        if (type(phase) is not int or phase != migration.phase
                or not isinstance(checksum, str) or not _CHECKSUM_RE.fullmatch(checksum)
                or not _checksum_matches(name, checksum, migration.checksum)
                or type(applied_at) not in (int, float) or not math.isfinite(applied_at)
                or applied_at <= 0):
            raise MigrationError(f"Migration ledger checksum or metadata mismatch: {name}")
        recorded[name] = (phase, checksum)
    names = [migration.name for migration in migrations]
    recorded_names = [name for name in names if name in recorded]
    if names[:len(recorded_names)] != recorded_names:
        raise MigrationError("Applied migrations are not an ordered inventory prefix")
    return recorded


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
    recorded = _recorded_rows(db, migrations)
    stage_expected = _cumulative_snapshot(recorded, migrations, snapshots)
    _validate_applied_objects(db, migrations, recorded, object_map, stage_expected)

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
