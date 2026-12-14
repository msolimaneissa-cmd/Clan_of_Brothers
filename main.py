"""Startup supervisor: single-instance lock, logging, crash-restart.

[قرار نهائي — قرار المالك] البوت مفيهوش أي تحديث ذاتي ولا أي تنزيل ملفات وقت التشغيل،
ولا أي نسخة احتياطية دائمة على القرص — النشر حصريًا عبر push على main
والاستضافة تعيد البناء تلقائيًا (/db_backup يستثنى: لقطة مؤقتة في temp خارج
ملفات البوت تُرسل لديسكورد وتُحذف فورًا). شغلانة هذا الملف واحدة فقط:
قفل نسخة واحدة (fcntl) + إعادة تشغيل بتراجع أُسّي عند الانهيارات العادية.
"""
import os
import signal
import subprocess
import sys
import time
import traceback
from contextlib import suppress

import settings

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# [إصلاح البند 9] قفل نسخة واحدة: عمليتان بوت معًا تتشاركان نفس SQLite وبوابة
# ديسكورد → تداخل أقفال وسجلات مزدوجة. القفل على مستوى نظام الملفات (fcntl)
# يحرر تلقائيًا عند موت العملية، فلا يوجد قفل متروك قديم أبدًا.
_INSTANCE_LOCK = ".cb_instance.lock"
# علامة العملية التابعة: تمنع أن يعيد الـ supervisor توليد نفسه إلى ما لا نهاية.
_SUPERVISOR_CHILD_ENV = "CB_SUPERVISOR_CHILD"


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
    fd = None
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with suppress(OSError):
            os.truncate(fd, 0)
        with suppress(OSError):
            os.write(fd, str(os.getpid()).encode("ascii"))
        return fd
    except OSError:
        # [إصلاح M-6] فشل القفل بعد فتح الملف كان يترك الوصف مفتوحًا (تسريب fd) —
        # نغلق الوصف هنا؛ حرر القفل تلقائيًا عند موت العملية، والفتح ليس قفلًا.
        if fd is not None:
            with suppress(OSError):
                os.close(fd)
        return None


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
    try:
        from runtime_logging import configure_logging

        configure_logging(base_dir=_BASE_DIR)
        from bot import start_bot
    except Exception:
        traceback.print_exc()
        raise
    start_bot()


# حلقة إعادة تشغيل للانهيارات العادية بتراجع أُسّي (5ث، 10ث، 20ث… بحد أقصى 60ث)
# وتصفير التراجع بعد 5 دقائق من تشغيل مستقر. إشارة الإيقاف تخرج فورًا كما هي.
_RESTART_INITIAL_DELAY = 5.0
_RESTART_MAX_DELAY = 60.0
_RESTART_RESET_UPTIME_SECONDS = 300.0


def _run():
    # Load project dotenv before selecting single-process vs. supervised startup.
    settings.load_environment(os.path.join(_BASE_DIR, ".env"))
    if (os.environ.get(_SUPERVISOR_CHILD_ENV, "").strip() == "1"
            or os.environ.get("CB_SINGLE_PROCESS", "").strip() == "1"):
        # العملية التابعة (أو المضيف الصغير بعملية واحدة) تشغّل البوت مباشرة؛
        # إعادة التشغيل بعد الخروج مسؤولية المُشرف أو مزوّد الاستضافة.
        os.environ.pop(_SUPERVISOR_CHILD_ENV, None)
        return _run_worker()
    env = dict(os.environ, **{_SUPERVISOR_CHILD_ENV: "1"})
    restart_delay = _RESTART_INITIAL_DELAY
    while True:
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
        if stopping[0]:
            return result
        # انهيار عادي: إعادة تشغيل بتراجع أُسّي، وتصفير التراجع بعد تشغيل مستقر.
        if time.monotonic() - started >= _RESTART_RESET_UPTIME_SECONDS:
            restart_delay = _RESTART_INITIAL_DELAY
        time.sleep(restart_delay)
        restart_delay = min(restart_delay * 2, _RESTART_MAX_DELAY)


if __name__ == "__main__":
    sys.exit(_run() or 0)
