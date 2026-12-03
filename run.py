#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
run.py — الملف الوحيد اللي بيشغّل كل حاجة 🚀
═══════════════════════════════════════════════
  python run.py        ← (ويندوز) أو  python3 run.py (لينكس)
  أو دبل كليك على start.bat

بيعمل لوحده:
  1) يتأكد بايثون والمكتبات — لو ناقصة بينزّلها
  2) يتأكد التوكن متظبط — لو ناقص بيقولك الخطوة بالخطوة
  3) يشغّل البوت — ولو وقع لأي سبب يرجع يشغّل نفسه تلقائيًا
     (عشان يفضل شغال مدى الحياة على أي جهاز/استضافة)
"""
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)

BANNER = """
╔══════════════════════════════════════════════╗
║   🤖 بوت Clan of Brothers — مشغّل واحد       ║
╚══════════════════════════════════════════════╝"""


def install_deps():
    """ينزّل المكتبات الناقصة (discord.py + Pillow + tzdata)."""
    try:
        __import__("discord")
        __import__("PIL")
        __import__("tzdata")
        return True
    except ImportError:
        pass
    print("📦 المكتبات مش موجودة — بيثبّتها دلوقتي (مرة واحدة بس)…")
    r = subprocess.call([sys.executable, "-m", "pip", "install", "-r",
                         "requirements.txt"])
    if r != 0:
        print("❌ مقدرتش أثبّت المكتبات — جرّب بنفسك:")
        print(f"   {sys.executable} -m pip install -r requirements.txt")
        return False
    print("✅ اتثبتت — كمّلنا ✅")
    return True


def check_token():
    """بيتأكد التوكن موجود قبل ما يشغّل."""
    sys.path.insert(0, HERE)
    import config as C
    if C.TOKEN:
        return True
    print("""
⚠️ مفيش توكن — لازم تعمل 3 خطوات الأول (مرة واحدة بس):

  1️⃣  افتح https://discord.com/developers/applications
      → New Application → اديها اسم → Bot → Reset Token → انسخ التوكن

  2️⃣  انسخ الملف `.env.example` وسمّيه `.env` (نفس المجلد) وحط جواه:
        DISCORD_TOKEN=التوكن_هنا
        GUILD_ID=رقم_سيرفرك        (اختياري — للأوامر الفورية)
      البوت بيقرأه تلقائيًا أول ما يشغّل.

  3️⃣  من نفس الصفحة: Bot → Privileged Gateway Intents → فعّل التلاتة:
      ✔ SERVER MEMBERS   ✔ MESSAGE CONTENT   ✔ PRESENCE
      (الpresence لازم لكشف بث الستريمرز تلقائيًا)

  وبعدين رجّع الملف ده تاني:  python run.py
""")
    return False


def run_bot():
    """يشغّل bot.py — ولو وقع يرجع يشغّل نفسه بعد 5 ثواني."""
    delay = 5
    while True:
        print("\n🚀 بيشغّل البوت… (لو عايز تقفله: Ctrl+C)")
        try:
            code = subprocess.call([sys.executable, "bot.py"])
        except KeyboardInterrupt:
            print("\n👋 اتقفل على طلبك — سلام!")
            return 0
        if code == 0:
            print("ℹ️ البوت خلص (كود 0) — هيشغل تاني بعد 5 ثواني…")
            time.sleep(5)
            delay = 5
        else:
            print(f"⚠️ البوت وقع (كود {code}) — إعادة تشغيل بعد {delay} ثواني…")
            time.sleep(delay)
            delay = min(delay * 2, 60)  # استنى أكتر شوية مع كل كراش


def main():
    print(BANNER)
    if sys.version_info < (3, 10):
        print("❌ محتاج Python 3.10 أو أحدث — حمّله من python.org")
        return 1
    if not install_deps():
        return 1
    if not check_token():
        return 1
    return run_bot()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n👋 سلام!")
        sys.exit(0)
