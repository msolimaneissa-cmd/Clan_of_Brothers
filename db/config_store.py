"""Guild configuration access using a caller-owned SQLite connection."""
import json


def get(db, guild_id):
    row = db.execute("SELECT data FROM guild_cfg WHERE guild_id=?", (guild_id,)).fetchone()
    try:
        return json.loads(row[0]) if row else {}
    except Exception:  # noqa: BLE001 — preserve legacy malformed-data handling
        return {}


def save(db, guild_id, data):
    db.execute("INSERT INTO guild_cfg (guild_id, data) VALUES (?, ?) "
               "ON CONFLICT(guild_id) DO UPDATE SET data=excluded.data",
               (guild_id, json.dumps(data, ensure_ascii=False)))
    db.commit()
