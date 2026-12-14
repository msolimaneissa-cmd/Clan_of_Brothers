"""Guild configuration access using a caller-owned SQLite connection.

إصلاح H21: قراءة cfg التالفة لم تعد تُخفى بإرجاع {} (كان ذلك يمحو الإعدادات عند
أول cfg_update لاحق). الآن التلف يُرفع صراحةً كـ ConfigCorruptionError، و
cfg_update تعمل read-modify-write داخل معاملة BEGIN IMMEDIATE واحدة كي لا
تسبق كتابة لوحة إدارة أخرى قراءة التعديل (سباق القراءة-ثم-الكتابة القديم).
"""
import json
import sqlite3


class ConfigCorruptionError(RuntimeError):
    """Stored guild_cfg row is corrupt and must not be silently reset."""


class PanelReferenceChanged(RuntimeError):
    """المرجع المحمي تغيّر أثناء انتظار ديسكورد؛ الكاتب الآخر لا يُسحق.

    [إصلاح سباق مرجع اللوحة] ترفع داخل دالة الحفظ من المستدعين عندما
    يكشف القراءة الطازجة داخل معاملة cfg_update أن مرجع اللوحة/الخانة
    لم يعد يطابق القيمة الملتقطة قبل الانتظار. رفعها يتراجع الكل
    ويبقي تسجيل المسار المتزامن سليمًا.Stored guild_cfg JSON is corrupt and must not be silently reset."""


def _decode(row, guild_id):
    if row is None:
        return {}
    try:
        data = json.loads(row[0])
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ConfigCorruptionError(
            f"guild_cfg row {guild_id} contains corrupt JSON; refusing to wipe settings") from exc
    if not isinstance(data, dict):
        raise ConfigCorruptionError(
            f"guild_cfg row {guild_id} is not a JSON object; refusing to wipe settings")
    return data


def get(db, guild_id):
    return _decode(db.execute("SELECT data FROM guild_cfg WHERE guild_id=?", (guild_id,)).fetchone(),
                   guild_id)


def cfg_update(db, guild_id, fn):
    """Read-modify-write one guild config inside a single BEGIN IMMEDIATE transaction.

    The mutation ``fn`` runs against a fresh re-read performed inside the write
    transaction, so a concurrent panel write cannot be lost between the read and
    the write. Any failure rolls the whole update back before the exception is
    re-raised; callers keep their transaction boundaries on the shared connection.
    """
    db.execute("BEGIN IMMEDIATE")
    try:
        # إعادة القراءة داخل المعاملة تمنع فقدان كتابة لوحة أخرى بين القراءة والكتابة
        data = _decode(db.execute(
            "SELECT data FROM guild_cfg WHERE guild_id=?", (guild_id,)).fetchone(), guild_id)
        fn(data)
        db.execute("INSERT INTO guild_cfg (guild_id, data) VALUES (?, ?) "
                   "ON CONFLICT(guild_id) DO UPDATE SET data=excluded.data",
                   (guild_id, json.dumps(data, ensure_ascii=False)))
        db.commit()
        return data
    except BaseException:
        try:
            db.rollback()
        except sqlite3.Error:  # pragma: no cover — rollback of a failed BEGIN
            pass
        raise


def save(db, guild_id, data):
    db.execute("INSERT INTO guild_cfg (guild_id, data) VALUES (?, ?) "
               "ON CONFLICT(guild_id) DO UPDATE SET data=excluded.data",
               (guild_id, json.dumps(data, ensure_ascii=False)))
    db.commit()
