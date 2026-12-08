"""Approved ROB RUN snapshots flow through the existing tracked guide panels."""
import sqlite3
from pathlib import Path
from unittest.mock import patch

import config as C
from cogs import rob_run


_MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "phase17_rob_run_sync.sql"


def test_setup_panel_factories_reuse_approved_snapshot_and_last_change(tmp_path):
    db = str(tmp_path / "rob-run-panels.sqlite")
    guild_id = 123456789012345678
    snapshot_hash = "a" * 64
    old_hash = "b" * 64
    with sqlite3.connect(db) as conn:
        conn.executescript(_MIGRATION.read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO rob_run_snapshots VALUES (?,?,?,?,?,?,?,?,?)",
            (guild_id, "collections", snapshot_hash, "Verified collections", "Item A × 4\nCrate: $50",
             "https://docs.example.org/rob-run/collections", 1_800_000_000, 1_800_000_000, 77),
        )
        conn.execute(
            "INSERT INTO rob_run_snapshot_history "
            "(guild_id,section,old_hash,new_hash,old_title,new_title,source_url,diff_summary,changed_at,reviewer_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (guild_id, "collections", old_hash, snapshot_hash, "Old collections", "Verified collections",
             "https://docs.example.org/rob-run/collections", "+ Item A × 4", 1_800_000_000, 77),
        )

    with (patch.object(C, "DB_FILE", db),
          patch.object(C, "ROB_RUN_SOURCE_HOST", "api.example.org"),
          patch.object(C, "ROB_RUN_SOURCE_LINK_HOST", "docs.example.org")):
        specs = {key: factory for _channel, key, factory, _view in rob_run.panel_specs(guild_id)}
        collections = specs["rob_run_collections"]()
        updates = specs["rob_run_updates"]()

    source_field = next(field for field in collections.fields if field.name == rob_run._SOURCE_FIELD)
    assert "Item A" in source_field.value
    assert "docs.example.org/rob-run/collections" in source_field.value
    update_field = next(field for field in updates.fields if field.name == rob_run._UPDATE_FIELD)
    assert "Item A" in update_field.value
    assert "reviewer `77`" in update_field.value


def test_unreviewed_baseline_is_not_rendered_as_a_published_snapshot(tmp_path):
    db = str(tmp_path / "rob-run-baseline.sqlite")
    guild_id = 321098765432109876
    with sqlite3.connect(db) as conn:
        conn.executescript(_MIGRATION.read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO rob_run_snapshots "
            "(guild_id,section,content_hash,title,content_text,source_url,checked_at,changed_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (guild_id, "collections", "a" * 64, "Unreviewed baseline", "baseline text",
             "https://docs.example.org/rob-run/collections", 1_800_000_000, 1_800_000_000),
        )

    with (patch.object(C, "DB_FILE", db),
          patch.object(C, "ROB_RUN_SOURCE_HOST", "api.example.org"),
          patch.object(C, "ROB_RUN_SOURCE_LINK_HOST", "docs.example.org")):
        factory = next(factory for _channel, key, factory, _view in rob_run.panel_specs(guild_id)
                       if key == "rob_run_collections")
        embed = factory()
    assert not any(field.name == rob_run._SOURCE_FIELD for field in embed.fields)
    assert any("Source" in field.name for field in embed.fields)


def test_panel_factory_fails_closed_on_partial_migration(tmp_path):
    db = str(tmp_path / "partial.sqlite")
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE rob_run_snapshots (guild_id INTEGER)")
    with patch.object(C, "DB_FILE", db):
        factory = next(factory for channel, key, factory, _view in rob_run.panel_specs(123)
                       if key == "rob_run_collections")
        try:
            factory()
        except rob_run.RobRunDeliveryError:
            pass
        else:
            raise AssertionError("A partial schema must not make setup overwrite a tracked card")
