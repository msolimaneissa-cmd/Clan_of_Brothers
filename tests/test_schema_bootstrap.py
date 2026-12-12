"""Bootstrap schema tests use only an in-memory synthetic SQLite database."""
import sqlite3

from db.schema import initialize_schema


def test_fresh_schema_is_idempotent_and_keeps_data():
    with sqlite3.connect(":memory:") as db:
        initialize_schema(db, {"youtube": {}})
        db.execute("INSERT INTO guild_cfg(guild_id, data) VALUES(1, '{}')")
        db.commit()
        initialize_schema(db, {"youtube": {}})
        assert db.execute("SELECT guild_id FROM guild_cfg").fetchall() == [(1,)]
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"guild_cfg", "mvp_period_runs", "streamer_platform_state", "xp", "shop_deals"} <= tables


def test_legacy_mvp_rows_are_flagged_for_channel_resolution():
    with sqlite3.connect(":memory:") as db:
        db.execute("""CREATE TABLE mvp_period_runs (
            guild_id INTEGER NOT NULL, period_kind TEXT NOT NULL, period_key TEXT NOT NULL,
            winner_id INTEGER NOT NULL, points INTEGER NOT NULL, status TEXT NOT NULL,
            message_id INTEGER, send_attempted_at REAL, lease_until REAL NOT NULL DEFAULT 0,
            reward_applied INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
            updated_at REAL NOT NULL, PRIMARY KEY (guild_id, period_kind, period_key))""")
        db.execute("INSERT INTO mvp_period_runs VALUES (1, 'weekly', 'w', 2, 3, 'pending', NULL, NULL, 0, 0, 0, 0)")
        db.commit()
        initialize_schema(db, {})
        assert db.execute("SELECT announcement_channel_id, legacy_reward_unknown, channel_resolution_required "
                          "FROM mvp_period_runs").fetchone() == (0, 0, 1)
