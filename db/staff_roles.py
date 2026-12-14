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


def protected_records(db, guild_id, allowed_keys):
    """[إصلاح H-1] معرّفات الأدوار المحمية (Verified/Mover/المستويات/الدول) لكل سيرفر."""
    try:
        rows = db.execute(
            "SELECT role_key,role_id FROM protected_role_ids WHERE guild_id=?",
            (guild_id,),
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {str(key): int(role_id) for key, role_id in rows if key in allowed_keys and role_id}


def protected_register(db, guild_id, role_key, role_id, allowed_keys):
    if role_key not in allowed_keys or int(role_id) <= 0:
        raise ValueError("مفتاح الرتبة المحمية أو معرّفها غير صالح")
    db.execute(
        "INSERT INTO protected_role_ids(guild_id,role_key,role_id) VALUES(?,?,?) "
        "ON CONFLICT(guild_id,role_key) DO UPDATE SET role_id=excluded.role_id",
        (guild_id, role_key, int(role_id)),
    )
    db.commit()
