"""Startup supervisor and file-only update recovery; no database access."""
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from contextlib import suppress
from pathlib import Path

import settings

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_PENDING = ".cb_update_pending.json"
_HEARTBEAT = ".cb_update_heartbeat.json"
_BLOCKED = ".cb_update_blocked.json"
_ALERT = ".cb_update_alert.json"
_CORE = ("config.py", "settings.py", "bidi_utils.py", "cogs/social.py", "bot.py", "main.py")
# [إصلاح البند 9] قفل نسخة واحدة: عمليتان بوت معًا تتشاركان نفس SQLite وبوابة
# ديسكورد → تداخل أقفال وسجلات مزدوجة. القفل على مستوى نظام الملفات (fcntl)
# يحرر تلقائيًا عند موت العملية، فلا يوجد قفل متروك قديم أبدًا.
_INSTANCE_LOCK = ".cb_instance.lock"


def _acquire_instance_lock():
    """Try to hold the single-instance file lock; return the fd or None.

    fcntl غير متوفر على منصات غير POSIX — حينها نكمل بدون حماية (نفس السلوك
    القديم) كي لا يتعطل إقلاع البوت على بيئات التطوير.
    """
    try:
        import fcntl
    except ImportError:
        return None
    path = os.path.join(_BASE_DIR, _INSTANCE_LOCK)
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with suppress(OSError):
            os.truncate(fd, 0)
        with suppress(OSError):
            os.write(fd, str(os.getpid()).encode("ascii"))
        return fd
    except OSError:
        return None


class RecoveryRequired(RuntimeError):
    """Partial installation needs supervisor recovery."""


def _atomic_write(path, data):
    directory = os.path.dirname(path)
    fd, temp = tempfile.mkstemp(prefix=".cb-update-", dir=directory)
    try:
        if os.path.isfile(path) and not os.path.islink(path):
            os.fchmod(fd, stat.S_IMODE(os.stat(path).st_mode))
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _write_json(path, obj):
    _atomic_write(path, json.dumps(obj, sort_keys=True).encode("utf-8"))


def _load_json(path):
    try:
        info = os.lstat(path)
        if os.path.islink(path) or info.st_nlink != 1:
            raise RuntimeError("Unsafe updater metadata")
        with open(path, encoding="utf-8") as stream:
            return json.load(stream)
    except FileNotFoundError:
        return None


def _safe_target(base, rel, db_path):
    base = os.path.realpath(base)
    if not rel or os.path.isabs(rel) or ".." in Path(rel).parts:
        raise ValueError("Unsafe update path")
    path = os.path.join(base, rel)
    if os.path.exists(path) and os.stat(path).st_nlink != 1:
        raise ValueError("Hard-linked update target")
    if os.path.commonpath((base, os.path.realpath(path))) != base:
        raise ValueError("Update path escapes project")
    current = base
    for part in Path(rel).parts:
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise ValueError("Symlink in update path")
    protected = [os.path.abspath(db_path), os.path.abspath(db_path) + "-wal",
                 os.path.abspath(db_path) + "-shm", os.path.join(base, ".env")]
    for item in protected:
        if os.path.realpath(path) == os.path.realpath(item):
            raise ValueError("Update target is protected")
        if os.path.exists(path) and os.path.exists(item) and os.path.samefile(path, item):
            raise ValueError("Update target aliases protected file")
    return path


def _saved_sha_path(base=None):
    return os.path.join(os.path.abspath(base or _BASE_DIR), ".last_commit_sha")


def prepare_update(base, staged, db_path, sha):
    """Snapshot all replaced files before installing any; never overwrite backups."""
    base = os.path.realpath(base)
    boot_id = os.environ.get("CB_UPDATER_BOOT_ID", "")
    if os.environ.get("CB_UPDATER_WORKER") != "1" or not boot_id:
        raise RuntimeError("Update requires the supervised startup path")
    pending = os.path.join(base, _PENDING)
    state = _load_json(pending)
    if state and state.get("phase") not in ("healthy", "rolled_back"):
        raise RuntimeError("Previous update is not settled")
    blocked = _load_json(os.path.join(base, _BLOCKED)) or {}
    if blocked.get("sha") == sha:
        raise RuntimeError("Previously failed update is blocked")
    names = sorted(set(_CORE) | set(staged))
    paths = {name: _safe_target(base, name, db_path) for name in names}
    if any(not os.path.isfile(paths[name]) for name in _CORE):
        raise RuntimeError("Missing core file; cannot take last-good snapshot")
    backup_root = os.path.join(base, "backups", "last_good")
    if os.path.islink(os.path.join(base, "backups")) or os.path.islink(backup_root):
        raise RuntimeError("Backup directory must not be a symlink")
    os.makedirs(backup_root, mode=0o700, exist_ok=True)
    backup = os.path.join(backup_root, uuid.uuid4().hex)
    os.mkdir(backup, 0o700)
    manifest = {}
    for rel in names:
        target = paths[rel]
        if os.path.exists(target):
            with open(target, "rb") as stream:
                contents = stream.read()
            backup_path = os.path.join(backup, rel)
            os.makedirs(os.path.dirname(backup_path), mode=0o700, exist_ok=True)
            _atomic_write(backup_path, contents)
            manifest[rel] = hashlib.sha256(contents).hexdigest()
        else:
            manifest[rel] = None
    previous_sha_path = _saved_sha_path(base)
    if os.path.islink(previous_sha_path):
        raise RuntimeError("Update state must not be a symlink")
    for protected in (os.path.abspath(db_path), os.path.abspath(db_path) + "-wal",
                      os.path.abspath(db_path) + "-shm", os.path.join(base, ".env")):
        if (os.path.realpath(previous_sha_path) == os.path.realpath(protected)
                or (os.path.exists(previous_sha_path) and os.path.exists(protected)
                    and os.path.samefile(previous_sha_path, protected))):
            raise RuntimeError("Update state aliases a protected file")
    try:
        with open(previous_sha_path, encoding="utf-8") as stream:
            previous_sha = stream.read().strip()
    except FileNotFoundError:
        previous_sha = ""
    state = {"phase": "installing", "sha": sha, "attempts": 0, "backup": backup,
             "origin_boot": boot_id,
             "manifest": manifest,
             "installed": {name: hashlib.sha256(raw).hexdigest() for name, raw in staged.items()},
             "db_path": os.path.abspath(db_path),
             "saved_sha_path": previous_sha_path, "previous_sha": previous_sha}
    _write_json(pending, state)
    try:
        for rel, content in staged.items():
            target = paths[rel]
            os.makedirs(os.path.dirname(target), exist_ok=True)
            _atomic_write(target, content)
        _atomic_write(previous_sha_path, (sha + "\n").encode("utf-8"))
        state["phase"] = "pending"
        _write_json(pending, state)
    except Exception:
        try:
            restore_update(base, state)
        except Exception as error:
            raise RecoveryRequired("Update needs supervisor recovery") from error
        raise
    return state


def restore_update(base, state):
    """Restore verified snapshots; failed rollback leaves pending state in place."""
    base = os.path.realpath(base)
    root = os.path.realpath(os.path.join(base, "backups", "last_good"))
    backup = os.path.realpath(state["backup"])
    if os.path.commonpath((root, backup)) != root or backup == root:
        raise RuntimeError("Invalid backup directory")
    contents = {}
    for rel, digest in state["manifest"].items():
        _safe_target(base, rel, state["db_path"])
        if digest is not None:
            source = os.path.join(backup, rel)
            if os.path.islink(source) or os.path.commonpath((backup, os.path.realpath(source))) != backup:
                raise RuntimeError("Invalid snapshot path")
            with open(source, "rb") as stream:
                raw = stream.read()
            if hashlib.sha256(raw).hexdigest() != digest:
                raise RuntimeError("Snapshot integrity check failed")
            contents[rel] = raw
    # Refuse to overwrite unrelated changes made after the snapshot.
    for rel, original in state["manifest"].items():
        dest = _safe_target(base, rel, state["db_path"])
        if os.path.isfile(dest):
            with open(dest, "rb") as stream:
                current = hashlib.sha256(stream.read()).hexdigest()
        else:
            current = None
        allowed = {original, state["installed"].get(rel, original)}
        if current not in allowed:
            raise RuntimeError("Updated file changed outside recovery; manual review needed")
    for rel, digest in state["manifest"].items():
        dest = _safe_target(base, rel, state["db_path"])
        if digest is None:
            if os.path.isfile(dest):
                os.unlink(dest)
        else:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            _atomic_write(dest, contents[rel])
    _atomic_write(state["saved_sha_path"], (state["previous_sha"] + "\n").encode())
    _write_json(os.path.join(base, _BLOCKED), {"sha": state["sha"]})
    _write_json(os.path.join(base, _ALERT), {"sha": state["sha"]})
    state["phase"] = "rolled_back"
    _write_json(os.path.join(base, _PENDING), state)


def record_failed_boot(base):
    path = os.path.join(base, _PENDING)
    state = _load_json(path)
    if not state or state.get("phase") != "pending":
        return False
    state["attempts"] += 1
    _write_json(path, state)
    if state["attempts"] >= 2:
        restore_update(base, state)
        return True
    return False


def _clear_last_good_snapshots(base):
    """Delete all update-rollback snapshots once an update is proven healthy.

    السياسة: البوت بلا نسخ احتياطية دائمة؛ لقطة التراجع العابرة أثناء التحديث
    تُمسح بالكامل أول ما يثبت الإقلاع الجديد صحته فلا تبقى أي ملفات على القرص.
    """
    base_real = os.path.realpath(base)
    root = os.path.realpath(os.path.join(base, "backups", "last_good"))
    if os.path.commonpath((base_real, root)) != base_real or root == base_real:
        return
    if not os.path.isdir(root):
        return
    for name in os.listdir(root):
        target = os.path.join(root, name)
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target, ignore_errors=True)
        else:
            with suppress(OSError):
                os.unlink(target)


def mark_ready(base):
    path = os.path.join(base, _PENDING)
    state = _load_json(path)
    _write_json(os.path.join(base, _HEARTBEAT), {"sha": (state.get("previous_sha", "")
                if state and state.get("phase") == "rolled_back" else
                state.get("sha", "") if state else "")})
    if (state and state.get("phase") == "pending"
            and os.environ.get("CB_UPDATER_BOOT_ID") != state.get("origin_boot")):
        state["phase"] = "healthy"
        _write_json(path, state)
        _clear_last_good_snapshots(base)


def _run_worker():
    # [إصلاح البند 9] العامل الوحيد المسموح يحتفظ بقفل النسخة — نسخة ثانية
    # (استضاعة عالقة/تشغيل يدوي موازي) تخرج فورًا بدل التداخل في SQLite والبوابة.
    lock_fd = _acquire_instance_lock()
    if lock_fd is None:
        try:
            import fcntl  # noqa: F401 — الحماية مدعومة والقفل مشغول فعلاً
            print("⛔ في نسخة تانية من البوت شغّالة في نفس المجلد — مش هشغّل نسخة موازية. "
                  "| Another bot instance already holds the single-instance lock.", flush=True)
            return 1
        except ImportError:
            pass               # منصة بلا fcntl: لا حماية متاحة — نكمل كما كان
    os.environ["CB_UPDATER_BOOT_ID"] = uuid.uuid4().hex
    try:
        from runtime_logging import configure_logging

        configure_logging(base_dir=_BASE_DIR)
        from bot import start_bot
    except Exception:
        traceback.print_exc()
        raise
    start_bot()


# إصلاح M28: حلقة إعادة تشغيل للانهيارات العادية بتراجع أُسّي (5ث، 10ث، 20ث…
# بحد أقصى 60ث) وتصفير التراجع بعد 5 دقائق من تشغيل مستقر. مسار التحديث
# (installing/pending) يُعاد تشغيله فورًا كما كان، وحالات التحديث المستقرة
# (healthy/rolled_back) أو إشارة الإيقاف تخرج كما في السلوك القديم بالضبط.
_RESTART_INITIAL_DELAY = 5.0
_RESTART_MAX_DELAY = 60.0
_RESTART_RESET_UPTIME_SECONDS = 300.0


def _run():
    # Load project dotenv before selecting single-process vs. supervised startup.
    settings.load_environment(os.path.join(_BASE_DIR, ".env"))
    if os.environ.get("CB_SINGLE_PROCESS", "").strip() == "1":
        # Small hosts can run one foreground process when the auto-updater is off.
        # The provider must restart it after exit; updater installs stay disabled
        # because the supervisor/worker marker is deliberately absent.
        state = _load_json(os.path.join(_BASE_DIR, _PENDING))
        if state and state.get("phase") == "installing":
            restore_update(_BASE_DIR, state)
        elif state and state.get("phase") == "pending":
            record_failed_boot(_BASE_DIR)
        os.environ.pop("CB_UPDATER_WORKER", None)
        return _run_worker()
    if os.environ.get("CB_UPDATER_WORKER") == "1":
        return _run_worker()
    env = dict(os.environ, CB_UPDATER_WORKER="1")
    restart_delay = _RESTART_INITIAL_DELAY
    while True:
        state = _load_json(os.path.join(_BASE_DIR, _PENDING))
        if state and state.get("phase") == "installing":
            restore_update(_BASE_DIR, state)
        started = time.monotonic()
        child = subprocess.Popen([sys.executable, os.path.join(_BASE_DIR, "main.py")], env=env)
        previous = signal.getsignal(signal.SIGTERM)
        stopping = [False]

        def stop_child(_sig, _frame, running=child, stop_flag=stopping):
            stop_flag[0] = True
            running.terminate()

        signal.signal(signal.SIGTERM, stop_child)
        try:
            result = child.wait()
        finally:
            signal.signal(signal.SIGTERM, previous)
        state = _load_json(os.path.join(_BASE_DIR, _PENDING))
        if stopping[0]:
            return result
        if state and state.get("phase") in ("installing", "pending"):
            # مسار التحديث: إعادة تشغيل فورية بلا تراجع — نفس السلوك القديم.
            if state.get("phase") == "pending":
                record_failed_boot(_BASE_DIR)
            continue
        if state:
            # حالة تحديث مستقرة (healthy/rolled_back) تطلب الخروج كما كان سابقًا.
            return result
        # انهيار عادي (بلا حالة تحديث معلقة): إعادة تشغيل بتراجع أُسّي.
        if time.monotonic() - started >= _RESTART_RESET_UPTIME_SECONDS:
            restart_delay = _RESTART_INITIAL_DELAY
        time.sleep(restart_delay)
        restart_delay = min(restart_delay * 2, _RESTART_MAX_DELAY)


if __name__ == "__main__":
    sys.exit(_run() or 0)
