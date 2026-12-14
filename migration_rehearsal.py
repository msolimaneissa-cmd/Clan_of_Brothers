"""Offline in-memory rehearsal of proposed migrations; never changes the source.

Not invoked by the bot. This is not a backup, a production migration runner,
proof of compatibility, or authorization to migrate. Proposed objects, including
the phase13 audit, phase14 legacy effects, phase15 streamer effects and phase16
operations/ticket feedback, come from migration_readiness. The snapshot includes
sensitive data in memory and may be paged to swap. Do not use on frozen evidence.
"""
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

import migration_readiness

_MAX_BYTES = 64 * 1024 * 1024
_TIMEOUT = 15.0


class RehearsalError(RuntimeError):
    """The source or proposal is not safe to rehearse without manual review."""


def _verify_streamer_guard_tables(stage):
    """Require source streamer tables; never fabricate them in a rehearsal."""
    required = {
        'streamers': {'guild_id', 'user_id', 'followers_role_id', 'category_id', 'ch_live', 'ch_yt', 'ch_fans'},
        'streamer_channels': {'guild_id', 'user_id', 'platform', 'kind', 'channel_id', 'active'},
        'streamer_platform_state': {'guild_id', 'user_id', 'platform'},
    }
    for table, columns in required.items():
        exists = stage.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? COLLATE NOCASE",
            (table,),
        ).fetchone()
        if not exists:
            raise RehearsalError(f'Source lacks required core {table} table for phase15 guards')
        present = {row[1].casefold() for row in stage.execute(f'PRAGMA table_info({table})').fetchall()}
        if not {column.casefold() for column in columns} <= present:
            raise RehearsalError(f'Core {table} table lacks columns required by phase15 guards')


def rehearse(path):
    """Apply the proposed migrations only to a bounded in-memory snapshot.

    Allows partial proposed schemas only when each existing object matches the
    exact proposal; incompatible objects require review. Never writes a migrated DB.
    SQLite/OS may access or create WAL/SHM or temporary files; callers must use
    only an approved, isolated disposable copy and protect memory and swap.
    """
    if not isinstance(path, str) or not path or path == ':memory:':
        raise ValueError('An explicit existing database path is required')
    migrations = migration_readiness.validate_migration_inventory()
    uri = 'file:' + quote(os.path.abspath(path), safe='/') + '?mode=ro'
    deadline = time.monotonic() + _TIMEOUT
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as source:
        pages = source.execute('PRAGMA page_count').fetchone()[0]
        page_size = source.execute('PRAGMA page_size').fetchone()[0]
        if not 0 < pages * page_size <= _MAX_BYTES:
            raise RehearsalError('Source size outside rehearsal limit')

        def progress(_status, _remaining, total):
            if time.monotonic() >= deadline or total * page_size > _MAX_BYTES:
                raise RehearsalError('Snapshot exceeded limits')

        with closing(sqlite3.connect(':memory:')) as stage:
            source.backup(stage, pages=128, progress=progress, sleep=0.05)
            _verify_streamer_guard_tables(stage)
            expected = migration_readiness._proposed_schema()
            if set(expected) != set(migration_readiness._OBJECTS):
                raise RehearsalError('Proposed schema incomplete')
            # An existing name is accepted only if type, case and SQL match the
            # trusted proposal exactly. Never infer compatibility from IF NOT EXISTS.
            # إصلاح M32/L36 (وعي إعادة البناء): كائن قائم بـDDL قديم يُقبل فقط إذا كان
            # هناك ترحيل معلّق يعيد بناءه صراحةً (DROP TABLE <name>) — إعادة البناء
            # ستستبدله بالاقتراح النهائي، والفحص النهائي بعد التنفيذ يظل حكمًا مطلقًا.
            existing_rows = stage.execute(
                'SELECT name,type,sql FROM sqlite_master WHERE name COLLATE NOCASE IN (' +  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
                ','.join('?' for _ in migration_readiness._OBJECTS) + ')',
                tuple(migration_readiness._OBJECTS)).fetchall()
            directory = Path(migration_readiness.__file__).resolve().parent / 'migrations'
            rebuild_targets = set()
            for _mig in migrations:
                _script = (directory / _mig).read_text(encoding='utf-8')
                for _mt in re.finditer(r'DROP\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"\'\[`]*(\w+)',
                                       _script, re.IGNORECASE):
                    rebuild_targets.add(_mt.group(1).lower())
            existing = {}
            for name, kind, sql in existing_rows:
                if name not in expected:
                    raise RehearsalError('Existing proposed object differs; manual review required')
                if (kind, sql) != expected[name] and name.lower() not in rebuild_targets:
                    raise RehearsalError('Existing proposed object differs; manual review required')
                existing[name] = (kind, sql)
            directory = Path(migration_readiness.__file__).resolve().parent / 'migrations'
            # Phase 1 lacks IF NOT EXISTS; skip it only when its sole object
            # already matches. Remaining scripts create only missing objects.
            names = [name for name in migrations
                     if name != 'phase1_panel_publish_attempts.sql' or 'panel_publish_attempts' not in existing]
            scripts = [(directory / name).read_text(encoding='utf-8') for name in names]
            if time.monotonic() >= deadline:
                raise RehearsalError('Rehearsal exceeded time limit')
            stage.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            try:
                stage.executescript('BEGIN IMMEDIATE;\n' + '\n'.join(scripts) + '\nCOMMIT;')
                if stage.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise RehearsalError('Staged integrity check failed')
                rows = stage.execute(
                    'SELECT name,type,sql FROM sqlite_master WHERE name COLLATE NOCASE IN (' +  # nosec B608 — معرفات SQL ثابتة داخلية (مدققة يدويًا: لا مدخلات مستخدم)
                    ','.join('?' for _ in migration_readiness._OBJECTS) + ')',
                    tuple(migration_readiness._OBJECTS)).fetchall()
                actual = {name: (kind, sql) for name, kind, sql in rows}
                if actual != expected:
                    raise RehearsalError('Staged schema differs from proposal')
            except sqlite3.Error as ex:
                if stage.in_transaction:
                    stage.rollback()
                raise RehearsalError('Staged migration or integrity check failed') from ex
            finally:
                stage.set_progress_handler(None, 0)
    return {'migrations': len(scripts), 'objects': len(actual)}
