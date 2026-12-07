"""Trusted staff role IDs; caller supplies the allowed role names."""
import sqlite3


def records(db, guild_id, allowed_names):
    try:
        rows = db.execute(
            "SELECT role_name,role_id FROM trusted_staff_roles WHERE guild_id=?",
            (guild_id,),
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {str(name): int(role_id) for name, role_id in rows if name in allowed_names and role_id}


def register(db, guild_id, role_name, role_id, allowed_names):
    if role_name not in allowed_names or int(role_id) <= 0:
        raise ValueError("رتبة الإدارة أو معرّفها غير صالح")
    db.execute(
        "INSERT INTO trusted_staff_roles(guild_id,role_name,role_id) VALUES(?,?,?) "
        "ON CONFLICT(guild_id,role_name) DO UPDATE SET role_id=excluded.role_id",
        (guild_id, role_name, int(role_id)),
    )
    db.commit()
