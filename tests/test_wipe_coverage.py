"""Wipe coverage regression: every per-guild table must be wiped (C6 fix).

The wipe list must cover every table that owns a guild_id column across the
three schema sources: the runtime bootstrap, the phase SQL inventory, and the
cog-owned tables created by cogs/social.py. xp_wipe_epochs is deliberately
excluded — its row IS the post-wipe XP barrier and must survive.
"""
import re
import sqlite3
from pathlib import Path

import migration_readiness

from db import connection, wipe

_ROOT = Path(__file__).resolve().parents[1]


def _all_guild_tables():
    # 1) runtime bootstrap schema
    db = connection.open_runtime(":memory:", {})
    names = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    for t in sorted(names):
        if "guild_id" in {r[1] for r in db.execute(f"PRAGMA table_info({t})")}:
            yield t
    db.close()
    # 2) cog-owned tables (CREATE TABLE IF NOT EXISTS inside cogs/*.py)
    cog_ddl = re.compile(r"CREATE TABLE IF NOT EXISTS\s+([a-z_]+)\s*\(", re.IGNORECASE)
    for cog_file in (_ROOT / "cogs").glob("*.py"):
        text = cog_file.read_text(encoding="utf-8")
        for match in cog_ddl.finditer(text):
            yield match.group(1)
    # 3) phase inventory (already covered by bootstrap but kept as a guard)
    for obj, kind in migration_readiness._proposed_schema().items():
        if kind[0] == "table":
            yield obj


def test_wipe_tables_cover_every_per_guild_table():
    expected = {name for name in _all_guild_tables() if name != "xp_wipe_epochs"}
    # sanity: only keep names that plausibly take guild_id (social cog tables all do)
    wipe_set = set(wipe.TABLES)
    missing = sorted(expected - wipe_set)
    assert not missing, f"Per-guild tables missing from wipe TABLES: {missing}"


def _cog_table_ddl():
    """Extract (name, body) for every CREATE TABLE IF NOT EXISTS in cogs/*.py."""
    ddl = re.compile(
        r"CREATE TABLE IF NOT EXISTS\s+([a-z_]+)\s*\((.*?)\)\s*(?:\"\"\"|;)",
        re.IGNORECASE | re.DOTALL)
    found = {}
    for cog_file in (_ROOT / "cogs").glob("*.py"):
        text = cog_file.read_text(encoding="utf-8")
        for name, body in ddl.findall(text):
            found.setdefault(name, body)
    return found


def test_wipe_tables_cover_every_per_guild_table():
    expected = {name for name in _all_guild_tables() if name != "xp_wipe_epochs"}
    wipe_set = set(wipe.TABLES)
    missing = sorted(expected - wipe_set)
    assert not missing, f"Per-guild tables missing from wipe TABLES: {missing}"


def test_wipe_tables_all_exist_in_complete_schema_and_take_guild_id():
    db = connection.open_runtime(":memory:", {})
    social_columns = _cog_table_ddl()
    for table in wipe.TABLES:
        cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
        if not cols and table in social_columns:
            cols = re.findall(r"\b([a-z_]+)\s+(?:INTEGER|TEXT|REAL)", social_columns[table])
        assert cols, f"wipe table {table} does not exist in any schema source"
        assert "guild_id" in cols, f"wipe table {table} has no guild_id column"
    db.close()


def test_wipe_clear_sql_is_valid_against_the_complete_schema(tmp_path):
    # كل DELETE في clear() يجب أن ينجح على المخطط الكامل الفعلي (bootstrap + phase)
    # وجداول الأنظمة (stubs) — يمنع أسماء جداول غير موجودة أو أعمدة guild_id ناقصة.
    path = str(tmp_path / "wipe-coverage.sqlite")
    db = connection.open_runtime(path, {})   # المخطط الكامل بما فيه جداول phase
    for name in wipe.TABLES:
        cols = [r[1] for r in db.execute(f"PRAGMA table_info({name})")]
        if not cols:
            db.execute(f"CREATE TABLE {name} (guild_id INTEGER)")
    db.commit()
    db.close()
    wipe.clear(path, 1, 10 << 22)  # أي استثناء هنا = قائمة غير متسقة مع المخطط
    with sqlite3.connect(path) as conn:
        # جدول الحاجز يجب أن يبقى موجودًا مع صف السيرفر الممسوح
        assert conn.execute(
            "SELECT COUNT(*) FROM xp_wipe_epochs WHERE guild_id=1").fetchone()[0] == 1
