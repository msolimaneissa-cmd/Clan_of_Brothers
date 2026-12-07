"""Legacy applied-update bookkeeping on a caller-owned SQLite connection."""


def get_applied(db, guild_id):
    rows = db.execute(
        "SELECT update_id, applied_at, summary FROM applied_updates WHERE guild_id=?",
        (guild_id,)).fetchall()
    return {uid: (float(ts), summary or "") for uid, ts, summary in rows}


def mark_applied(db, guild_id, update_id, summary, now):
    db.execute(
        "INSERT OR REPLACE INTO applied_updates (guild_id, update_id, applied_at, summary) VALUES (?,?,?,?)",
        (guild_id, update_id, now, (summary or "")[:300]))
    db.commit()


def ensure_baseline(db, guild_id, baseline, applied, now):
    changed = False
    for uid, desc in baseline:
        if uid not in applied:
            db.execute(
                "INSERT OR IGNORE INTO applied_updates (guild_id, update_id, applied_at, summary) VALUES (?,?,?,?)",
                (guild_id, uid, now, f"مطبّق مسبقًا — {desc}"))
            changed = True
    if changed:
        db.commit()
