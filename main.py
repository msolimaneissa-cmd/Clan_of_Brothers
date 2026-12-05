# -*- coding: utf-8 -*-
"""نقطة التشغيل الافتراضية لمواقع الاستضافة مع نظام إصلاح ذاتي قبل الإقلاع (Pre-Boot Self-Heal)."""
import os
import sys
import traceback
import urllib.request

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv_minimal():
    """يقرأ متغيرات .env الخفيفة عند غيابها من البيئة حتى يعمل الإصلاح الذاتي قبل الإقلاع."""
    env_path = os.path.join(_BASE_DIR, ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except Exception:
        pass


def _emergency_github_sync() -> bool:
    """يسحب أحدث نسخة سليمة من ملفات الكود من GitHub إذا فشل الإقلاع لمنع تعليق الاستضافة."""
    _load_dotenv_minimal()
    token = (
        os.environ.get("AUTO_UPDATE_TOKEN")
        or os.environ.get("GH_TOKEN")
        or os.environ.get("GIT_TOKEN", "")
    ).strip()
    repo = os.environ.get("AUTO_UPDATE_REPO", "msolimaneissa-cmd/Clan_of_Brothers").strip()
    branch = os.environ.get("AUTO_UPDATE_BRANCH", "main").strip()
    if not token or not repo:
        return False

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.raw+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ClanOfBrothers-PreBootHeal",
    }
    updated = False
    for rel in ("config.py", "features.py", "bot.py", "main.py"):
        url = f"https://api.github.com/repos/{repo}/contents/{rel}?ref={branch}"
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
            compile(raw.decode("utf-8"), rel, "exec")
            dst = os.path.join(_BASE_DIR, rel)
            old_bytes = b""
            if os.path.isfile(dst):
                with open(dst, "rb") as fh:
                    old_bytes = fh.read()
            if raw != old_bytes:
                tmp = f"{dst}.heal.tmp"
                with open(tmp, "wb") as fh:
                    fh.write(raw)
                os.replace(tmp, dst)
                updated = True
                print(f"🩹 [Pre-Boot Heal] تم تحديث {rel} من GitHub ({branch})!", flush=True)
        except Exception as ex:
            print(f"⚠️ [Pre-Boot Heal] تعذّر تحديث {rel}: {ex}", flush=True)
    return updated


def _run():
    try:
        from bot import start_bot
    except Exception:
        print("❌ [Pre-Boot] فشل تحميل البوت عند الإقلاع:", flush=True)
        traceback.print_exc()
        if os.environ.get("_CB_HEALED_ONCE") != "1":
            print("🔄 [Pre-Boot Heal] جاري سحب أحدث نسخة سليمة من GitHub وإعادة التشغيل...", flush=True)
            if _emergency_github_sync():
                os.environ["_CB_HEALED_ONCE"] = "1"
                os.execv(sys.executable, [sys.executable, *sys.argv])
        raise
    start_bot()


if __name__ == "__main__":
    _run()
