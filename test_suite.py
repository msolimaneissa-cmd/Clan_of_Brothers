# -*- coding: utf-8 -*-
"""حزمة اختبارات شاملة — تشغيل: python3 test_suite.py (خروج 0 = كل حاجة تمام)."""
import os
import py_compile
import re
import sqlite3
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
sys.path.insert(0, HERE)

PASSED, FAILED = [], []


def check(name, cond, extra=""):
    if cond:
        PASSED.append(name)
        print(f"  ✅ {name}")
    else:
        FAILED.append(name)
        print(f"  ❌ {name} {extra}")


print("═══ 1) الترجمة والفحص الساكن ═══")
for f in ("bot.py", "config.py", "run.py", "make_assets.py"):
    try:
        py_compile.compile(os.path.join(HERE, f), doraise=True)
        check(f"compile {f}", True)
    except Exception as e:
        check(f"compile {f}", False, str(e))

r = subprocess.run([sys.executable, "-m", "pyflakes", "bot.py", "config.py",
                    "run.py", "make_assets.py"], capture_output=True, text=True)
check("pyflakes clean (exit 0)", r.returncode == 0, r.stdout[:400])

print("═══ 2) الاستيراد والجداول ═══")
import config as C          # noqa: E402
import bot                  # noqa: E402
check("import config+bot", True)

con = sqlite3.connect(os.path.join(HERE, "clan_brothers.db"))
tables = {r[0] for r in con.execute(
    "SELECT name FROM sqlite_master WHERE type='table'")}
need_tables = {"guild_cfg", "warnings", "xp", "xp_month", "services",
               "streamers", "suggestions", "temp_voices", "smart_rooms",
               "invite_stats", "invite_cache"}
check(f"11+ tables ({len(tables)})", need_tables <= tables,
      f"missing={need_tables - tables}")
check("no giveaway tables", "giveaways" not in tables
      and "giveaway_entries" not in tables)
con.close()

print("═══ 3) الرتب الجميلة والصلاحيات ═══")
role_consts = [v for k, v in vars(C).items()
               if k.endswith("_ROLE") and isinstance(v, str)]
pat = re.compile(r"^\S+\s*┇\s*.+\s*·\s*.+$")
bad = [v for v in role_consts if not pat.match(v)]
check(f"roles bilingual emoji pattern ({len(role_consts)})", not bad, str(bad))

cf = [d for d in C.STAFF_ROLE_DEFS if d[0] == C.CO_FOUNDER_ROLE][0]
check("Co-Founder without administrator", "administrator" not in cf[3])
check("Founder keeps administrator", "administrator" in
      [d for d in C.STAFF_ROLE_DEFS if d[0] == C.FOUNDER_ROLE][0][3])
check("Co-Founder cmd level 4 (no /wipe)", C.STAFF_LEVELS[C.CO_FOUNDER_ROLE] == 4)
check("Founder cmd level 5", C.STAFF_LEVELS[C.FOUNDER_ROLE] == 5)
check("ROLE_HIERARCHY covers staff+specials",
      len(C.ROLE_HIERARCHY) >= 17)

print("═══ 3.5) عقد التوافق config↔bot (فك التوپلات زي bot.py حرفيًا) ═══")
try:
    for name, color, hoist, keys in C.STAFF_ROLE_DEFS:      # نفس سطر run_setup
        assert isinstance(hoist, bool), f"hoist مش bool في {name}"
        assert isinstance(keys, list) and keys and \
            all(isinstance(k, str) for k in keys), f"keys مش لستة نصوص في {name}"
    check("STAFF_ROLE_DEFS unpack (name,color,hoist,keys)", True)
except Exception as e:
    check("STAFF_ROLE_DEFS unpack (name,color,hoist,keys)", False, str(e))
try:
    for name, color, hoist in C.SPECIAL_ROLE_DEFS:          # نفس سطر run_setup
        assert isinstance(hoist, bool), f"hoist مش bool في {name}"
    check("SPECIAL_ROLE_DEFS unpack (name,color,hoist)", True)
except Exception as e:
    check("SPECIAL_ROLE_DEFS unpack (name,color,hoist)", False, str(e))
try:
    for e, cn in C.ARAB_NATIONS + C.FOREIGN_NATIONS:        # نفس سطر run_setup
        pass
    for e, gn in C.GAMES:
        pass
    for min_lvl, title, items in C.HELP_SECTIONS:
        assert isinstance(items, list)
    for threshold, secs in C.AUTO_SLOW_RULES:
        pass
    for min_lvl, role_name in reversed(C.LEVEL_ROLE_RULES):
        pass
    for topic, slow in C.CHANNEL_SPECS.values():
        assert isinstance(topic, str)
    for em, nm in C.PLATFORM_META.values():
        pass
    check("كل جداول الإعدادات تفك صح (دول/ألعاب/help/سلو/مستويات/منصات)", True)
except Exception as e:
    check("كل جداول الإعدادات تفك صح (دول/ألعاب/help/سلو/مستويات/منصات)",
          False, str(e))

print("═══ 3.6) حماية الضغطات المتأخرة (قاعدة الثلاث ثواني) ═══")
import datetime as _dt
import inspect as _inspect


class _FakeInter:
    def __init__(self, age):
        self.created_at = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(
            seconds=age)


check("ضغطة عادية (0.5ث) بتعدي", bot._stale_click(_FakeInter(0.5)) is False)
check("ضغطة متأخرة (5ث) بتتفلتر", bot._stale_click(_FakeInter(5.0)) is True)
_v = [n for n, o in vars(bot).items()
      if _inspect.isclass(o) and issubclass(o, bot._SafeView)
      and o not in (bot._SafeView,)]
_m = [n for n, o in vars(bot).items()
      if _inspect.isclass(o) and issubclass(o, bot._SafeModal)
      and o not in (bot._SafeModal,)]
check(f"كل الأزرار بترث الحماية ({len(_v)})", len(_v) >= 22, str(_v))
check(f"كل النوافذ بترث الحماية ({len(_m)})", len(_m) >= 7, str(_m))

print("═══ 4) النصوص الاحترافية ═══")
re_ = C.rules_embed()
check("rules_embed = 7 fields", len(re_.fields) == 7, str(len(re_.fields)))
check("rules footer EN digest", re_.footer and "English digest" in (re_.footer.text or ""))
check("rules mention clan role", C.CLAN_ROLE.split("｜")[0] in
      (re_.description or "") or any(C.CLAN_ROLE.split("｜")[0] in f.value
                                     for f in re_.fields))
g = C.gate_embed()
check("gate footer links note", g.footer and "links" in g.footer.text.lower())
for name, txt in (("help", "Command Guide"), ("levelup", "في انتظارك")):
    src = open("bot.py", encoding="utf-8").read()
    check(f"polish marker: {name}", txt in src)

print("═══ 5) فلتر الشتائم ═══")
caught_ar = ["كسمك", "كس امك", "كس اختك", "متناك", "معرص", "عرص", "قحبة",
             "شرموط", "خنزير", "يلعن", "ابن الكلب", "اكسك", "فوك", "خرا",
             "خرااا", "طيز", "طيزك", "نني", "خانثي", "خنثي", "عاهرة",
             "كسأمرك"]
caught_en = ["fuck", "f*ck", "fvck", "fck", "sht", "shit", "bitch", "asshole",
             "nigger", "cunt", "dick", "pussy", "bastard"]
innocent = ["موسخه", "زباله", "وسخه", "حيوان", "hello world", "nice game",
            "إخراج", "duck", "shot", "price", "face", "الكوباية في الزبالة"]
miss = [w for w in caught_ar + caught_en if bot.profanity_hit(w) is None]
check(f"profanity catches {len(caught_ar)+len(caught_en)}", not miss,
      f"missed={miss}")
fp = [w for w in innocent if bot.profanity_hit(w)]
check(f"innocent pass ({len(innocent)})", not fp, f"false={fp}")
check("f*ck bypass handled", bot.profanity_hit("you f*cking noob") is not None)
check("fck vowel-drop bypass", bot.profanity_hit("what the fck") is not None)
check("sht bypass", bot.profanity_hit("sht happens") is not None)
check("إخراج not caught by خرا", bot.profanity_hit("إخراج") is None)
check("duck not caught by dick", bot.profanity_hit("duck") is None)
check("timeout2 min", C.PROFANITY_TIMEOUT_MIN == 2)

print("═══ 6) الفلاتر اللطيفة + السلو التلقائي + الإحصائيات ═══")
check("caps constants", C.CAPS_MAX_RATIO == 0.72 and C.CAPS_MIN_LEN == 14)
check("emoji cap", C.EMOJI_MAX == 12)
src = open("bot.py", encoding="utf-8").read()
check("handle_gentle_filters exists", "async def handle_gentle_filters" in src)
check("auto slow rules desc",
      all(C.AUTO_SLOW_RULES[i][0] > C.AUTO_SLOW_RULES[i + 1][0]
          for i in range(len(C.AUTO_SLOW_RULES) - 1)))
check("auto slow watches main chat", C.CH_CHAT in C.AUTO_SLOW_NAMES
      and C.CH_ENGLISH_CHAT in C.AUTO_SLOW_NAMES)
check("auto_slow_task + _track_auto_slow",
      "async def auto_slow_task" in src and "_track_auto_slow(" in src)
check("stats_task exists", "async def stats_task" in src)
check("stats channel in run_setup", "C.CH_STATS" in src)

print("═══ 7) ترتيب المهام في الهوك ═══")
hook = src[src.find("async def setup_hook"):src.find("\nbot = SamBot()")]
for t in ("lockdown_watchdog", "temp_voice_cleanup", "voice_xp_task",
          "daily_backup", "stats_task", "auto_slow_task", "stream_watch_task"):
    check(f"task started: {t}", f"{t}.start()" in hook)
check("giveaway task removed", "giveaway_task" not in hook)
check("12+ persistent views", hook.count("self.add_view(") >= 12)

print("═══ 8) خط أنابيب on_message ═══")
om = src[src.find("async def on_message("):]
om = om[:om.find("\n@bot.event") if "\n@bot.event" in om else 3000]
marks = [f"# {i})" for i in range(1, 9)]
# الخطوات مكتوبة كتعليقات مرقّمة — نتحقق من الترتيب الزمني
positions = [om.find(m) for m in marks]
check("pipeline steps 1-8 in order",
      all(p > 0 for p in positions) and positions == sorted(positions),
      str(positions))
check("auto slow hooked in on_message", "_track_auto_slow(message)" in om)

print("═══ 9) الأمان: wipe + harden + عقوبات ═══")
check("wipe keeps SETUP_CHANNEL", "C.SETUP_CHANNEL" in src and "guild.channels" in src)
wipe_seg = src[src.find("async def wipe_cmd"):src.find("# ── الإشراف ──")]
check("wipe clears all guild tables",
      all(t in wipe_seg for t in
          ("guild_cfg", "warnings", "xp", "xp_month", "services",
           "streamers", "suggestions", "temp_voices", "smart_rooms",
           "invite_cache", "invite_stats")))
check("wipe uses correct automod API",
      "fetch_automod_rules()" in wipe_seg
      and "fetch_auto_moderation_rules" not in wipe_seg)
check("harden in run_setup", src[src.find("async def run_setup"):
                                 src.find("async def run_setup") + 9000]
      .count("harden_guild") >= 1)
fix_i = src.find("async def run_fixperms")
check("harden in run_fixperms", "harden_guild" in src[fix_i:src.find("async def create_streamer_hub")])
check("trap channel const", "𝗗𝗼𝗻𝘁-𝗧𝘆𝗽𝗲" in C.CH_TRAP or "dont-type" in C.CH_TRAP.lower())
check("join raid → lockdown", "async def handle_join_raid" in src
      and src[src.find("async def handle_join_raid"):
              src.find("async def handle_join_raid") + 2400]
      .count("start_lockdown") >= 1)

print("═══ 10) الأوامر الجديدة والملحقات ═══")
cmds = re.findall(r'@bot\.tree\.command\(name="([^"]+)"', src)
critical = {"setup", "wipe", "fixperms", "profile", "announce",
            "help", "leaderboard", "ban", "warn", "raidmode"}
check("no giveaway command", "giveaway" not in set(cmds))
check(f"slash commands ({len(cmds)})", critical <= set(cmds),
      f"missing={critical - set(cmds)}")
check("appeal modal class", "class TicketAppealModal" in src)
check("appeal button custom_id", 'custom_id="ticket_appeal"' in src)
check("appeal in prefix map", '"appeal": "استئناف"' in src)
check("announce event_time", "event_time: str" in src
      and "create_scheduled_event" in src)
check("profile rank card attach", "attachment://rank.png" in src
      and "make_rank_card" in src)
check("giveaway system fully removed",
      "GiveawayJoinView" not in src and "giveaway_cmd" not in src
      and "giveaway_task" not in src and "GIVEAWAY" not in src
      and "giveaways" not in src)

print("═══ 11) صور الألواح ═══")
ps = src[src.find("async def _panel_sender"):src.find("async def _panel_sender") + 900]
check("_panel_sender image param", "image_name" in ps)
for key in ('image_name="verify"', 'image_name="rules"', 'image_name="tickets"',
            'image_name="shop"'):
    check(f"panel wired {key}", key in src)
check("roles panel gif", 'filename="roles.gif"' in src)

print("═══ 12) الأصول: خطوط + GIFs + متطلبات ═══")
from PIL import Image, ImageDraw, ImageFont  # noqa: E402
from PIL import features as pilf            # noqa: E402
check("PIL raqm (Arabic shaping)", pilf.check("raqm"))
for f in ("Tajawal-Regular.ttf", "Tajawal-Bold.ttf"):
    p = os.path.join("assets", "fonts", f)
    ok = os.path.exists(p)
    if ok:
        try:
            ft = ImageFont.truetype(p, 28)
            img = Image.new("RGB", (300, 50), (0, 0, 0))
            d = ImageDraw.Draw(img)
            bb = d.textbbox((0, 0), "المستوى 15", font=ft)
            ok = bb[2] > bb[0]
        except Exception:
            ok = False
    check(f"font {f} renders Arabic", ok)
gifs = ["warning", "verify", "rules", "welcome", "roles", "shop", "tickets"]
missing = [g for g in gifs if not os.path.exists(os.path.join("assets", g + ".gif"))]
check("7 gifs present", not missing, str(missing))
req = open("requirements.txt", encoding="utf-8").read()
check("requirements discord.py+Pillow",
      "discord.py" in req and "Pillow" in req)
for f in ("Dockerfile", "docker-compose.yml", ".env.example", "run.py"):
    check(f"{f} exists", os.path.exists(f))

print("═══ 13) نظافة شاملة ═══")
allsrc = ""
for f in ("bot.py", "config.py", "run.py", "make_assets.py"):
    allsrc += open(f, encoding="utf-8").read()
check("no #_THREADS placeholder", "#_THREADS" not in allsrc)
check("no TODO/FIXME", "TODO" not in allsrc and "FIXME" not in allsrc)
check("no hardcoded token", not re.search(r"MT[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{6,}", allsrc))

print("═══ 14) تدفق البوابة والترحيب ═══")
check("GateView verify id", 'custom_id="gate_verify"' in src)
check("welcome footer polish", "بيتك" in src)
check("levelup polish", "في انتظارك" in src)
check("setup report divider", "تم بناء السيرفر بالكامل" in src)

print("═══ 15) كشف البث التلقائي (مجّاني — بدون API) ═══")
# أعمدة الهجرة
import sqlite3 as _sq
_con = _sq.connect(os.path.join(HERE, "clan_brothers.db"))
_cols = {r[1] for r in _con.execute("PRAGMA table_info(streamers)")}
_con.close()
check("streamers migration cols",
      {"platforms", "is_live", "auto_live", "live_platform",
       "last_video_id"} <= _cols, str(_cols))
check("presence intent on", bot.intents.presences is True)
check("on_presence_update exists", "async def on_presence_update" in src)
check("stream_watch started in hook", "stream_watch_task.start()" in
      src[src.find("async def setup_hook"):src.find("setup_hook_persistent")])
check("/streamer connect exists", 'name="connect"' in src)
check("/streamer status private", 'name="status"' in src and
      src[src.find('name="status"'):src.find('name="status"') + 2400]
      .count("ephemeral=True") >= 1)
check("hub hidden from @everyone",
      'guild.default_role: ov(view_channel=False)' in src)
check("connect edits own row only",
      src[src.find('async def streamer_connect_cmd'):
          src.find('async def streamer_connect_cmd') + 2200]
      .count("interaction.user.id") >= 2 and
      "member: discord.Member" not in
      src[src.find('async def streamer_connect_cmd'):
          src.find('async def streamer_connect_cmd') + 900])

# استخراج المنصات
pp = bot.parse_platforms
got = {}
got.update(pp("https://www.youtube.com/@CoolGamer"))
got.update(pp("https://twitch.tv/SomeStreamer"))
got.update(pp("https://kick.com/some-slug"))
got.update(pp("https://www.tiktok.com/@player1"))
got.update(pp("https://www.facebook.com/CoolPage"))
check("parse 5 platforms",
      got.get("youtube") == "@CoolGamer" and got.get("twitch") == "somestreamer"
      and got.get("kick") == "some-slug" and got.get("tiktok") == "@player1"
      and got.get("facebook") == "CoolPage", str(got))
check("parse channel-id", pp("youtube.com/channel/UCabcdefghijklmnopqrst")
      .get("youtube", "").startswith("UC"))
check("bare platform", bot._bare_platform("twitch", "Ninja") == "ninja"
      and bot._bare_platform("youtube", "@Me") == "@Me")

# محللات الردود (ببيانات على شكل الحقيقي)
tw_live = bot._twitch_parse([{"data": {"user": {"login": "x",
      "stream": {"title": "Ranked!", "createdAt": "2026-12-01T10:00:00Z",
                 "viewersCount": 1234}}}}], "x")
tw_off = bot._twitch_parse([{"data": {"user": {"login": "x", "stream": None}}}], "x")
check("twitch parse live/off",
      tw_live["live"] and tw_live["viewers"] == 1234 and not tw_off["live"])
try:
    bot._twitch_parse([{"data": {"user": None}}], "ghost")
    check("twitch bad handle raises", False)
except ValueError:
    check("twitch bad handle raises", True)
k_live = bot._kick_parse({"livestream": {"is_live": True, "title": "hey",
                                         "viewer_count": 55}}, "slug")
k_off = bot._kick_parse({"livestream": None}, "slug")
check("kick parse live/off",
      k_live["live"] and k_live["viewers"] == 55 and not k_off["live"])
check("tiktok scan unknown (wall)", bot._tiktok_scan("x" * 100, "@a") is None)
check("tiktok scan offline",
      bot._tiktok_scan("x" * 60000, "@a") == {"live": False})
check("tiktok scan live",
      bot._tiktok_scan('x' * 60000 + '"isLiveRoom":1', "@a")["live"] is True)

# RSS + صفحة الواتش
_fixture = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><yt:videoId>vidAAA</yt:videoId><title>البث المباشر الآن</title>
<media:liveBroadcastDetails><isLiveNow>true</isLiveNow></media:liveBroadcastDetails></entry>
<entry><yt:videoId>vidBBB</yt:videoId><title>فيديو عادي</title></entry></feed>"""
ents = bot._yt_feed_parse(_fixture)
check("yt feed parse", len(ents) == 2 and ents[0]["video_id"] == "vidAAA"
      and ents[1]["video_id"] == "vidBBB")
check("yt watch live marker",
      bot._yt_watch_live('x "isLiveBroadcast":true y')
      and not bot._yt_watch_live('x "isLiveBroadcast":false y'))

# حواف الكشف — إعلان مرة واحدة لكل تغيّر
D = bot._stream_decide
check("edge offline→live", D(False, None, {"live": True}) == ["live_on"])
check("edge live→live silent", D(True, "v1", {"live": True, "video_id": "v1"}) == [])
check("edge live→off", D(True, "v1", {"live": False, "video_id": "v1"}) == ["live_off"])
check("edge new video", D(False, "v1", {"live": False, "video_id": "v2"}) == ["video"])
check("edge live start hides video",
      D(False, "v1", {"live": True, "video_id": "v2"}) == ["live_on"])
check("edge no change", D(False, "v1", {"live": False, "video_id": "v1"}) == [])

print("═══ 16) جاهزية ما قبل الإطلاق ═══")
check(".gitignore protects secrets", os.path.exists(".gitignore") and
      all(x in open(".gitignore", encoding="utf-8").read()
          for x in (".env", "clan_brothers.db", "backups/")))
check("CH_LEVELUP const + spec",
      hasattr(C, "CH_LEVELUP") and C.CH_LEVELUP in C.CHANNEL_SPECS)
check("levelup channel created in setup",
      "C.CH_LEVELUP" in src[src.find("async def run_setup"):
                            src.find("async def run_fixperms")])
check("levelup messages routed", "_levelup_target" in src)
check("/backup command", 'name="backup"' in src and "need_level(4)" in
      src[src.find('name="backup"'):src.find('name="backup"') + 600])
check("AutoMod backstop in setup", "create_automod_rule" in src and
      "mention_spam" in src)
check("DB_FILE from env", "DB_FILE" in open("config.py", encoding="utf-8").read())
check("docker persists data", "volumes" in open("docker-compose.yml",
      encoding="utf-8").read() and "./data" in open("docker-compose.yml",
      encoding="utf-8").read())
check("presence intent documented", "Presence" in open("README.md",
      encoding="utf-8").read())


print("═══ 17) إصلاحات النسخة النهائية ═══")
check("fix: category order (gateway on top via batched bulk order)",
      "await _bulk_order_positions(guild, [ordered]" in src and "reversed(ordered)" not in src)
check("fix: stats channel tracked by id", "stats_channel_id" in src)
check("fix: stats counts online too", "متصلين" in src and 'str(m.status)' in src)
check("fix: suggestion thread closes", 'getattr(interaction.message, "thread", None)' in src)
check("fix: suggestion double-decide guard", "اتحسم بالفعل" in src)
check("fix: hierarchy positions clamped", "max(1, me_top.position - 1)" in src)
check("fix: lockdown touch helper", "_touch_lockdown" in src
      and src.count("_touch_lockdown(") >= 2)
check("fix: raid scoped to wave joiners", "wave_ids" in src
      and "guild.members)[-50:]" not in src)
check("fix: raid no-avatar gets timeout not ban", "دخل أثناء موجة دخول مشبوهة" in src)
check("fix: raid verified members spared", "عدّى الكابتشا" in src)
check("fix: announce external event end_time", "end_time" in
      src[src.find("async def announce_cmd"):src.find("async def wipe_cmd")])
check("fix: streamer modal single-line placeholder",
      "twitch.tv/اسمك" in src and "placeholder=\"twitch.tv/...\\n" not in src)
check("fix: gate guards missing setup", "السيرفر متجهزش — شغّل `/setup` الأول." in src)
check("fix: on_ready refreshes streamer select",
      src[src.find("async def on_ready"):].count("refresh_streamer_select") >= 1)
check("fix: process_commands unchanged", "await bot.process_commands(message)" in src)
check("brand: SERVER_NAME used",
      "Clan of Brothers" in open("config.py", encoding="utf-8").read()
      and "C.SERVER_NAME" in src)
check("brand: ladies English label", "𝗟𝗮𝗱𝗶𝗲𝘀" in C.PRINCESS_ROLE or "Ladies" in C.PRINCESS_ROLE)
check("brand: old name gone",
      "سام المصري" not in src and "سام المصري" not in open("config.py",
                                                          encoding="utf-8").read()
      and "سام المصري" not in open("run.py", encoding="utf-8").read())

print("═══ 18) الروومات الذكية للألعاب ═══")
# ثوابت الإعدادات
for const in ("CH_SMART_ROOM", "SMART_EMPTY_GRACE", "SMART_MIN_LIFE",
              "SMART_COOLDOWN", "SMART_MAX_PER_OWNER", "SMART_MAX_ACTIVE",
              "SMART_GAME_SQUADS", "SMART_HANGOUT", "SMART_CINEMA"):
    check(f"config const {const}", hasattr(C, const))
check("squad sizes for all games",
      all(gn in C.SMART_GAME_SQUADS for _, gn in C.GAMES))
check("smart panel topic in CHANNEL_SPECS", C.CH_SMART_ROOM in C.CHANNEL_SPECS)
# الكود والربط
check("smart_rooms table created", "smart_rooms" in src)
check("wizard embeds", "def _sr_wizard_embed" in src and "def _sr_game_embed" in src)
check("factory panel embed", "def sr_panel_embed" in src)
check("create view registered", "SmartRoomCreateView()" in hook)
check("card view registered", "SmartCardView()" in hook)
check("create button custom_id", 'custom_id="sr_new"' in src)
check("card buttons custom_ids", 'custom_id="sr_ctl"' in src
      and 'custom_id="sr_claim"' in src)
check("owner panel buttons", all(f'custom_id="sro_{x}"' in src
      for x in ("lock", "limit", "rename", "kick", "transfer", "delete")))
check("smart cleanup started", "smart_room_cleanup.start()" in hook)
check("smart reconcile in on_ready", "smart_reconcile(g)" in src)
check("smart panel wired in setup",
      "C.CH_SMART_ROOM" in src[src.find("async def run_setup"):
                              src.find("async def run_fixperms")]
      and 'upsert_panel(guild, smart_ch, "smart_room"' in src)
check("voice event tracks smart rooms", "await smart_voice_track(member, before, after)" in src)
check("member leave hooks smart", "await smart_owner_left_guild(member)" in src)
check("wipe clears smart_rooms", "smart_rooms" in wipe_seg)
check("wipe clears new system tables",
      all(x in wipe_seg for x in ("intro_done", "daily_streak", "vouches",
                                  "profanity_strikes", "shop_deals")))
check("/myroom command exists", 'name="myroom"' in src)
check("auto squad limit per game", "SMART_GAME_SQUADS.get(game_tuple[1], 0)" in src)
check("LFG matchmaking announce", "_sr_announce_lfg" in src and "C.GCH_LFG" in src)
check("claim flow guards owner present", "المالك لسه موجود في الفويس" in src)
check("auto-delete on empty voice", "الفويس فضى — حذف تلقائي" in src)
check("abandoned room cleanup", "محدش دخلها — حذف تلقائي" in src)
check("restart self-heal", "اتلقت فاضية بعد إعادة التشغيل" in src)
check("closure summary to server log", "روم ذكية اتقفلت | Smart room closed" in src)
# custom_ids فريدة عبر المشروع كله — الاستثناء الوحيد الموثق: زوج توافق
# الستريمر (View دائم + Button داخل التذكرة) بنفس الـ custom_id عشان الأزرار
# القديمة تشتغل بعد restart، وكله بينادي نفس المنطق المشترك
ids = re.findall(r'custom_id="([^"]+)"', src)
dup = [x for x in set(ids) if ids.count(x) > 1]
check("custom_ids unique (compat pair exempt)",
      dup == ["ticket_st_accept"] or not dup, str(dup[:6]))
check("streamer accept logic shared",
      src.count("await _do_streamer_accept(interaction)") == 2)
# أسماء الأنواع: 3 أنواع في المعالج
check("wizard has 3 room types",
      all(v in src for v in ('value="game"', 'value="hangout"',
                             'value="cinema"')))

print("═══ 19) هيكلة السيرفر الجديدة + أنظمة التنشيط ═══")
setup_seg = src[src.find("async def run_setup"):src.find("async def run_fixperms")]

# — الهيكلة والتصنيفات —
check("8 categories exact order (Streams right at top after Gateway & News)",
      C.MAIN_CATEGORIES == [C.CAT_GATEWAY, C.CAT_NEWS, C.CAT_STREAMS, C.CAT_GENERAL,
                            C.CAT_GAMING, C.CAT_VOICE, C.CAT_SHOP, C.CAT_OPS]
      and "الكلان" not in C.CAT_STREAMS
      and "البثوث" in C.CAT_STREAMS)
check("old protect/tickets cats gone from config",
      not hasattr(C, "CAT_PROTECT") and not hasattr(C, "CAT_TICKETS"))
check("category order via batched bulk_channel_update",
      "bulk_channel_update(" in src and "cat.move(offset" not in src)
check("trap at end of gateway", "trap at end of gateway" in setup_seg)
check("trap no longer first in server",
      "trap.move(beginning=True)" not in src)
check("trap warning panel posted", 'upsert_panel(guild, trap, "trap_warn"'
      in setup_seg and 'image_name="warning"' in setup_seg)
check("trap warning embed in config",
      "def trap_warning_embed" in open("config.py", encoding="utf-8").read())
check("warning.gif asset exists",
      os.path.exists(os.path.join(C.ASSETS_DIR, "warning.gif")))
check("CH_LEVELUP lowercase no pipe",
      "|" not in C.CH_LEVELUP and C.CH_LEVELUP == C.CH_LEVELUP.lower())
check("levelup in news category",
      setup_seg.count("cats[C.CAT_NEWS]") >= 1 and
      "C.CH_LEVELUP" in setup_seg and "C.CH_ANNOUNCE" in setup_seg)
check("intro channel in setup", "C.CH_INTRO" in setup_seg)
check("intro spec exists", C.CH_INTRO in C.CHANNEL_SPECS)
check("readonly rooms enforced in fixperms",
      "C.READONLY_CHANNELS" in src)
check("readonly list exact",
      C.READONLY_CHANNELS == [
          C.CH_SHOP, C.CH_TICKETS, C.CH_SMART_ROOM, C.CH_ANNOUNCE, C.CH_LEVELUP,
          C.GAM_NEWS,
          C.CH_STREAM_YOUTUBE, C.CH_STREAM_KICK, C.CH_STREAM_TIKTOK,
          C.CH_STREAM_FACEBOOK, C.CH_STREAM_TWITCH,
      ])
check("gaming hub channels in setup",
      all(x in setup_seg for x in ("C.GAM_CHAT", "C.GAM_NEWS", "C.GAM_CLIPS"))
      and "C.GAM_LFG" not in setup_seg)
check("separate mode option kept",
      "GAME_SECTIONS_SEPARATE" in setup_seg and C.GAME_SECTIONS_SEPARATE is False)
check("tickets fallback to shop cat",
      "name=C.CAT_SHOP)" in src and 'hasattr(C, "CAT_TICKETS")' in src)

# — لوحة الرتب المنفصلة —
check("nations panel view", "class NationPanelView" in src)
check("games panel view", "class GamesPanelView" in src)
check("streamers panel view", "class StreamerPanelView" in src)
check("old combined panel gone", "class RolePanelsView" not in src)
check("alert buttons wired (news + pings only — tournaments removed)",
      all(f'custom_id="alert_{x}"' in src for x in ("news", "pings"))
      and 'custom_id="alert_tournaments"' not in src
      and not hasattr(C, "TOURNAMENT_ROLE")
      and not hasattr(C, "CH_TOURNAMENTS"))
check("alert toggle helper", "async def _toggle_alert_role" in src)
check("panel views registered in hook",
      all(x in hook for x in ("NationPanelView()", "GamesPanelView()",
                              "StreamerPanelView()")))
check("panel per message", "views = [NationPanelView(guild), GamesPanelView(guild)"
      in src)
check("refresh updates all panels",
      "zip(ids, views)" in src[src.find("async def refresh_streamer_select"):
                               src.find("async def refresh_streamer_select") + 800])
check("streamer panel embed mentions alerts",
      "الستريمرز والتنبيهات" in src and "أزرار التنبيهات" in src)

# — الفويس المؤقت —
check("move view uses discord.SelectOption",
      "discord.ui.SelectOption" not in src)
check("check replaced by async resolve",
      "async def _resolve_channel" in src
      and "await self._resolve_channel" in src
      and "def _check(self" not in src)
check("lock owner-only", "القفل لصاحب الروم أو الإدارة فقط" in src)
check("limit owner-only", "تحديد العدد لصاحب الروم أو الإدارة فقط" in src)
check("rename owner-only", "الاسم لصاحب الروم أو الإدارة فقط" in src)
check("claim available to insiders", "لازم تكون داخل الروم الأول" in src)

# — الطوارئ —
ld_seg = src[src.find("async def start_lockdown"):src.find("async def end_lockdown")]
end_seg = src[src.find("async def end_lockdown"):src.find("class LockdownEndView")]
check("lockdown locks verified role too",
      "VERIFIED_ROLE" in ld_seg and '"verified"' in ld_seg)
check("lockdown skips ops category",
      "CAT_OPS" in ld_seg and "ما بتتقفلش في الطوارئ" in ld_seg)
check("lockdown restore both formats",
      '"allow" in state' in end_seg and '"everyone" in state' in end_seg)

# — الروابط والفلتر —
links_seg = src[src.find("async def handle_links"):src.find("# ── الطبقة 5")]
check("links exempt before delete",
      links_seg.find("_is_exempt") < links_seg.find("is_scam"))
check("DM sent before ban",
      links_seg.find("member.send") < links_seg.find("guild.ban"))
prof_seg = src[src.find("async def handle_profanity"):src.find("# ── الطبقة 1")]
check("profanity skips admin chat", "CH_ADMIN" in prof_seg)
check("profanity staff exempt", "staff_level(member) >= 2" in prof_seg)
check("epic free pattern removed",
      "epic" not in open("config.py", encoding="utf-8").read())
check("stats interval 300+", C.STATS_INTERVAL >= 300)

# — فلتر الشتائم الإنجليزي الجديد —
def _hits(s):
    return any(r.search(s.lower()) for r in bot._EN_RX)
for s in ("f*ck", "f.u.c.k", "f u c k", "fck", "sht", "f0ck", "sh1t",
          "fuck", "shit", "STFU", "b!tch", "n1gga"):
    check(f"en filter catches: {s}", _hits(s))
for s in ("7/10", "500", "5/5", "50% off", "I got a 100", "a!!", "f16",
          "455", "class", "glass", "assistant", "flag", "shot", "peacock",
          "grass", "assassin", "assess", "kick", "777", "9/10 game",
          "bass guitar", "password", "assessment", "classic"):
    check(f"en filter safe: {s}", not _hits(s))
check("en pattern: first letter required",
      "idx > 0 and ch in" in src)

# — كارت الخبرة والاقتراحات —
check("rank avatar with_size",
      "display_avatar.with_size(256).read()" in src and ".read(size=" not in src)
sug_seg = src[src.find("async def handle_suggestions"):
              src.find("async def handle_gentle_filters")]
check("suggestions uses guild.id",
      "message.guild.id" in sug_seg and "message.guild_id" not in sug_seg)

# — إصلاحات مراجعة الـ setup —
check("alert roles protected from member mass-ping (mentionable=False)",
      C.MENTIONABLE_ROLES == []
      and all("mention_everyone" in d[3] for d in C.STAFF_ROLE_DEFS
              if d[0] in (C.CO_FOUNDER_ROLE, C.HEAD_ADMIN_ROLE)))
check("_ensure_role supports mentionable",
      "mentionable=None" in src and "r.mentionable != mentionable" in src)
check("setup passes mentionable to special roles",
      "name in C.MENTIONABLE_ROLES" in setup_seg)
check("inherit channels list exists",
      C.INHERIT_CHANNELS == [C.CH_CHAT, C.CH_INTRO, C.CH_SUGGESTIONS, C.GAM_CHAT])
fix_seg = src[src.find("async def run_fixperms"):src.find("async def create_streamer_hub")]
check("fixperms heals inherit channels",
      "C.INHERIT_CHANNELS" in fix_seg and "new_ows.pop" in fix_seg)
check("fixperms repairs roles panel",
      "C.CH_ROLES and isinstance" in fix_seg)
end_seg2 = src[src.find("async def end_lockdown"):src.find("class LockdownEndView")]
check("lockdown restore removes empty overwrites",
      "new_ows.pop(target, None)" in end_seg2 and
      "st.get(\"allow\")" in end_seg2)
check("no duplicate stats channel on re-setup",
      "👥・الأعضاء" in setup_seg and "stats_channel_id" in setup_seg and
      "ensure_voice(guild, vcat, C.CH_STATS" not in src)
check("welcome card is upsert not spam",
      "welcome_card" in setup_seg and "upsert_panel(guild, welcome_ch" in setup_seg)
check("rules + trap panels pinned",
      "async def _pin_panel" in src and
      setup_seg.count("await _pin_panel(") >= 2)
cfg_src = open("config.py", encoding="utf-8").read()
check("gate footer no fake links channel",
      "روم الروابط" not in cfg_src and "#links" not in cfg_src)

# — الصلاحيات المتدرجة —
ev = C.EVERYONE_SAFE_PERMS
check("everyone lost the 4 perms",
      all(x not in ev for x in ("attach_files", "use_external_emojis",
                                "change_nickname", "create_public_threads")))
check("level perms ladder roles",
      set(C.LEVEL_ROLE_PERMS) == {C.ACTIVE_ROLE, C.BROTHER_ROLE,
                                  C.LEGEND_ROLE})
check("ladder covers the 4 perms",
      {k for v in C.LEVEL_ROLE_PERMS.values() for k in v} ==
      {"change_nickname", "attach_files", "use_external_emojis",
       "create_public_threads"})
check("harden applies ladder", "C.LEVEL_ROLE_PERMS.get(r.name)" in src)

# — أنظمة التنشيط —
check("new tables created",
      all(x in src for x in ("intro_done", "daily_streak", "vouches")))
check("/daily command exists", 'name="daily"' in src)
check("daily escalating streak",
      "DAILY_STEP_XP" in src and "streak" in src and
      "DAILY_MAX_XP" in src)
check("no LFG / find-team command registered",
      'name="lfg"' not in src and 'name="team"' not in src)
check("admin room manager view persistent",
      "AdminRoomManagerView()" in hook and "class AdminRoomManagerView" in src)
check("/managerooms command registered",
      'name="managerooms"' in src and "async def manage_rooms_cmd" in src)
check("tournaments completely removed (command, view, role, channel)",
      'name="tournament"' not in src
      and "TournamentSignupView" not in src
      and "CH_TOURNAMENTS" not in src)
check("vouch button on card", 'custom_id="svc_vouch"' in src)
check("vouch self-rating blocked", "مينفعش تقييم خدمتك بنفسك" in src)
check("vouch avg saved and shown",
      "INSERT INTO vouches" in src and "AVG(stars)" in src
      and "_update_vouch_footer" in src)
check("report context menu",
      "context_menu" in src and "class ReportModal" in src)
check("report goes to punish log",
      "CH_PUNISH_LOG" in src[src.find("class ReportModal"):
                             src.find("async def _send_server_log")])
check("daily poll task completely removed",
      "async def daily_poll_task" not in src
      and "daily_poll_task.start()" not in hook
      and not hasattr(C, "DAILY_POLLS"))
check("live notify to server streams",
      "CH_SERVER_STREAMS" in src[src.find("async def _post_live"):
                                 src.find("async def _post_off")]
      and "Watch Now" in src)
check("intro xp handler wired",
      "async def handle_intro_xp" in src
      and "await handle_intro_xp(message, member)" in src)
check("intro xp one-time", "intro_done WHERE guild_id" in src)
check("post-captcha welcome with member number",
      "أنت العضو رقم" in src and "C.CH_INTRO" in
      src[src.find("class CaptchaModal"):src.find("class AskCodeView")])
check("help lists commands cleanly without tournament",
      all(x in open("config.py", encoding="utf-8").read()
          for x in ('"/daily"', '"/managerooms"'))
      and '"/tournament"' not in open("config.py", encoding="utf-8").read())

# — Docker —
df = open("Dockerfile", encoding="utf-8").read()
check("dockerfile libraqm packages",
      all(x in df for x in ("libraqm0", "libfribidi0", "libharfbuzz0b")))
dc = open("docker-compose.yml", encoding="utf-8").read()
check("backup container renamed",
      "clan-brothers-backup" in dc and "sam-egypt-backup" not in dc)

print("═══ 20) إصلاح الـ 14 ثغرة وعطل + توقيت مصر + فلتر متدرج + حماية المتجر المزدوجة ═══")
# — 1) توقيت مصر (Africa/Cairo) وتوقيت ديسكورد الديناميكي لكل عضو ببلده —
check("timezone config Africa/Cairo", C.TIMEZONE == "Africa/Cairo")
now_eg = C.now_cairo()
check("now_cairo timezone-aware", now_eg.tzinfo is not None)
ts_str = C.discord_ts(now_eg, "F")
check("discord_ts produces <t:UNIX:F>",
      bool(re.match(r"^<t:\d+:F>$", ts_str)), ts_str)
ts_full = C.discord_ts_full(now_eg)
check("discord_ts_full produces F + R",
      bool(re.match(r"^<t:\d+:F> \(<t:\d+:R>\)$", ts_full)), ts_full)
check("tzdata in requirements.txt", "tzdata" in req)
check("TZ=Africa/Cairo in Dockerfile", "Africa/Cairo" in df and "tzdata" in df)
check("TZ=Africa/Cairo in docker-compose", "Africa/Cairo" in dc)
check("daily uses Cairo tz + discord_ts_full",
      "C.now_cairo()" in src[src.find("async def daily_cmd"):src.find("class LfgJoinView")]
      and "C.discord_ts_full" in src[src.find("async def daily_cmd"):src.find("class LfgJoinView")])
check("announce parses Egypt tz + embeds dynamic ts + restricted to Level 4+",
      "tzinfo=C.BOT_TZ" in src[src.find("async def announce_cmd"):src.find("async def wipe_cmd")]
      and "C.discord_ts_full(vt)" in src[src.find("async def announce_cmd"):src.find("async def wipe_cmd")]
      and "@need_level(4)" in src[src.find('name="announce"'):src.find("async def announce_cmd")])

# — 2) فلتر الشتائم المتدرج (مسح + تحذير + طرد فويس + كتم متصاعد + سحب Verified) —
check("profanity_strikes table exists",
      "profanity_strikes" in tables)
check("profanity ladder escalates min → hr → days",
      len(C.PROFANITY_LADDER) >= 5
      and C.PROFANITY_LADDER[0][0] == 2
      and any(x[0] == 60 for x in C.PROFANITY_LADDER)
      and any(x[0] >= 1440 for x in C.PROFANITY_LADDER))
p1 = bot.profanity_penalty(1)
p2 = bot.profanity_penalty(2)
p3 = bot.profanity_penalty(3)
p4 = bot.profanity_penalty(4)
p5 = bot.profanity_penalty(5)
check("profanity penalty progression (2m→15m→60m→1d→3d)",
      p1[0] == 2 and p2[0] == 15 and p3[0] == 60 and p4[0] == 1440 and p5[0] == 4320
      and p1[1] is False and p3[1] is False and p4[1] is True and p5[1] is True,
      str((p1, p2, p3, p4, p5)))
# اختبار سلوكي لعداد المخالفات + تصفير المدة في SQLite (مع تنظيف فوري)
_test_gid, _test_uid = 999999999991, 999999999992
bot._db.execute("DELETE FROM profanity_strikes WHERE guild_id=?", (_test_gid,))
bot._db.commit()
s1 = bot._record_profanity_strike(_test_gid, _test_uid, now=1_000_000.0)
s2 = bot._record_profanity_strike(_test_gid, _test_uid, now=1_000_100.0)
s_decay = bot._record_profanity_strike(
    _test_gid, _test_uid, now=1_000_100.0 + C.PROFANITY_DECAY_DAYS * 86400 + 10)
bot._db.execute("DELETE FROM profanity_strikes WHERE guild_id=?", (_test_gid,))
bot._db.commit()
check("profanity strike DB increments & decays after 7d",
      (s1, s2, s_decay) == (1, 2, 1), str((s1, s2, s_decay)))
prof_full = src[src.find("async def handle_profanity"):src.find("# ── الطبقة 1")]
check("profanity kicks from voice channel", "move_to(None" in prof_full)
check("profanity strips VERIFIED_ROLE on repeat",
      "remove_roles" in prof_full and "C.VERIFIED_ROLE" in prof_full)
check("profanity clears legacy verify overwrite",
      "set_permissions(member, overwrite=None" in prof_full)

# — 3) حماية المتجر المزدوجة (لفل 5+ وتذكرة صفقة) —
check("shop_deals table exists", "shop_deals" in tables)
check("SHOP_MIN_LEVEL == 5", C.SHOP_MIN_LEVEL == 5)
bot._db.execute("DELETE FROM xp WHERE guild_id=?", (_test_gid,))
bot._db.commit()


class _FakeMember:
    def __init__(self, uid, roles=None):
        self.id = uid
        self.roles = roles or []
        self.guild = None


_m_low = _FakeMember(_test_uid)
ok_low, lvl_low, _ = bot._shop_level_ok(_test_gid, _m_low)
bot._db.execute("INSERT INTO xp (guild_id, user_id, xp) VALUES (?,?,?)",
                (_test_gid, _test_uid, 50 * 5 * 5))
bot._db.commit()
ok_lvl5, lvl_5, _ = bot._shop_level_ok(_test_gid, _m_low)
bot._db.execute("DELETE FROM xp WHERE guild_id=?", (_test_gid,))
bot._db.commit()
check("dual shop level gate blocks lvl<5 & allows lvl>=5",
      (not ok_low and lvl_low < 5) and (ok_lvl5 and lvl_5 == 5),
      str((ok_low, lvl_low, ok_lvl5, lvl_5)))
check("DealTicketView registered in setup_hook", "DealTicketView()" in hook)
check("deal ticket buttons on service card + shop + tickets",
      all(x in src for x in ('custom_id="svc_deal"', 'custom_id="shop_deal"',
                             'custom_id="ticket_deal"', 'custom_id="deal_confirm"',
                             'custom_id="deal_dispute"', 'custom_id="deal_close"')))
check("disputed deal close restricted to staff",
      'status == "disputed" and not is_staff' in src)

# — 4) التحقق من إصلاح كل الثغرات والأعطال الـ 14 —
# Bug #1: handle_spam repeat window uses * 3600 + DM before ban
spam_seg = src[src.find("async def handle_spam"):src.find("# ── الطبقة 3")]
check("fix #1: spam repeat window in seconds (* 3600) + DM before ban",
      "C.SPAM_REPEAT_HOURS * 3600" in spam_seg
      and spam_seg.find("member.send") < spam_seg.find("guild.ban"))
# Bug #2: STRONG_SCAM_RX does NOT ban legitimate steamcommunity.com
check("fix #2: legitimate steamcommunity.com NOT flagged as scam",
      not any(rx.search("https://steamcommunity.com/id/player123") for rx in bot.STRONG_SCAM_RX)
      and any(rx.search("https://steamcommun1ty.com/gift") for rx in bot.STRONG_SCAM_RX)
      and any(rx.search("https://stearncommunity.com/free") for rx in bot.STRONG_SCAM_RX))
# Bug #3: on_message_edit enforces profanity + links filters
edit_seg = src[src.find("async def on_message_edit"):src.find("async def on_message_delete")]
check("fix #3: on_message_edit enforces profanity & links",
      "handle_profanity(after" in edit_seg and "handle_links(after" in edit_seg)
# Bug #4: Anti-Nuke valid send() kwargs + NUKE_TIMEOUT_DAYS
nuke_seg = src[src.find("async def handle_audit_entry"):src.find("# ── وضع الطوارئ")]
check("fix #4: anti-nuke no invalid mention_everyone + uses NUKE_TIMEOUT_DAYS",
      "mention_everyone=True" not in nuke_seg
      and "AllowedMentions(everyone=True)" in nuke_seg
      and "C.NUKE_TIMEOUT_DAYS" in nuke_seg)
# Bug #5: /lock & /unlock apply to VERIFIED_ROLE as well as @everyone
lock_seg = src[src.find("async def lock_cmd"):src.find("async def slowmode_cmd")]
check("fix #5: /lock & /unlock handle VERIFIED_ROLE",
      lock_seg.count("C.VERIFIED_ROLE") >= 2)
# Bug #6: Temp voice uses verified_ows, locks VERIFIED_ROLE, & MoveView uses explicit selects
tv_seg = src[src.find("async def handle_temp_voice_join"):src.find("class TempVoiceLimitView")]
check("fix #6: temp voice security + lock VERIFIED_ROLE + MoveView select refs",
      "verified_ows(guild" in tv_seg
      and "self._member_sel" in tv_seg and "self._target_sel" in tv_seg
      and "self.children[0].values" not in tv_seg)
# Bug #7: SmartKickSelectView blocks staff & checks room voice membership
kick_seg = src[src.find("class SmartKickSelectView"):src.find("class SmartTransferSelectView")]
check("fix #7: smart kick protects staff & scopes voice disconnect",
      "staff_level(member) >= 2" in kick_seg
      and 'member.voice.channel.id in room["voice_ids"]' in kick_seg)
# Bug #8: VouchStarsView uses select.values[0] (not self.values[0])
vouch_seg = src[src.find("class VouchStarsView"):src.find("async def _update_vouch_footer")]
check("fix #8: VouchStarsView uses select.values[0]",
      "self.values" not in vouch_seg and "select.values[0]" in vouch_seg)
# Bug #9: discord.Poll(duration=timedelta(hours=24)) serializes cleanly
import discord as _d
_poll_ok = False
try:
    _p = _d.Poll(question="test?", duration=_dt.timedelta(hours=24))
    _p.add_answer(text="Yes", emoji="✅")
    _poll_ok = _p._to_dict().get("duration") == 24.0
except Exception:
    _poll_ok = False
check("fix #9: discord.Poll(timedelta(hours=24)) serializes cleanly", _poll_ok)
# Bug #10: create_scheduled_event passes privacy_level & entity_type
check("fix #10: scheduled events pass privacy_level & entity_type",
      src.count("PrivacyLevel.guild_only") >= 1
      and src.count("EntityType.external") >= 1)
# Bug #11: start_lockdown skips CH_VERIFY/CH_TRAP/CH_AFK/CH_STATS & LockdownEndView defers
check("fix #11: lockdown skips CH_VERIFY double-save & end defers",
      "C.normalize_discord_name(C.CH_VERIFY)" in ld_seg
      and "C.normalize_discord_name(C.CH_TRAP)" in ld_seg
      and "C.normalize_discord_name(C.CH_AFK)" in ld_seg
      and "await interaction.response.defer(ephemeral=True)" in
      src[src.find("class LockdownEndView"):src.find("@tasks.loop(seconds=30)")])
# Bug #12: Transcript uses UTF-8 BytesIO (not StringIO)
check("fix #12: ticket transcripts use UTF-8 BytesIO",
      "StringIO" not in src and 'io.BytesIO(transcript.encode("utf-8"))' in src)
# Bug #13: /wipe deletes tournament_entries via subquery & clears new tables; /clear uses count
check("fix #13: wipe deletes tournament_entries properly + new tables & /clear uses limit=count",
      "DELETE FROM tournament_entries WHERE tid IN" in wipe_seg
      and "SELECT id FROM tournaments WHERE guild_id=?" in wipe_seg
      and "profanity_strikes" in wipe_seg and "shop_deals" in wipe_seg
      and "purge(limit=count)" in src[src.find("async def clear_cmd"):src.find("async def lock_cmd")])
# Bug #14: CH_VERIFY role-based hide + _sr_announce_lfg unified fallback + cumulative level roles
check("fix #14: verify role overwrite + LFG unified fallback + cumulative level roles",
      "verify_ows[v_role] = ov(view_channel=False)" in setup_seg
      and "name=C.GAM_LFG" in src[src.find("async def _sr_announce_lfg"):src.find("async def delete_smart_room")]
      and "break" not in src[src.find("async def grant_level_roles"):src.find("def _levelup_target")])

# ─── 21. المراجعة الشاملة من الصفر (ثغرات الصلاحيات + الأعطال + الأداء والذاكرة) ───
print("═══ 21) المراجعة الشاملة (الصلاحيات + التزامن + الأداء والذاكرة) ═══")
# 1) سحب manage_channels / move_members / mute_members من الأعضاء العاديين
_sr_ow = bot._sr_owner_overwrite()
check("sec: smart room owner has NO manage_channels/move/mute",
      _sr_ow.manage_channels is not True
      and _sr_ow.move_members is not True
      and _sr_ow.mute_members is not True
      and _sr_ow.manage_messages is True)
_tv_join_seg = src[src.find("async def handle_temp_voice_join"):src.find("class TempVoiceNameModal")]
_tv_claim_seg = src[src.find("async def claim("):src.find("async def move_member(")]
check("sec: temp voice removes manage_channels & move_members + revokes old owner",
      "manage_channels=True" not in _tv_join_seg
      and "move_members=True" not in _tv_join_seg
      and "manage_channels=True" not in _tv_claim_seg
      and ("new_ows.pop(old_owner, None)" in _tv_claim_seg
           or "_tv_sync_overwrites(ch" in _tv_claim_seg))
_hub_seg = src[src.find("async def create_streamer_hub"):src.find("async def remove_streamer_hub")]
check("sec: streamer hub category removes manage_channels",
      "manage_channels=True" not in _hub_seg)
# 2) سجلات الإدارة قراءة فقط (منع حذف الأدلة)
check("sec: audit_log_ows read-only for punish/server logs",
      "def audit_log_ows(" in src
      and "manage_messages=False" in src[src.find("def audit_log_ows"):src.find("def verified_ows")]
      and "overwrites=log_ows" in setup_seg
      and "audit_log_ows(guild)" in fix_seg)
# 3) سد ثغرة الحروف غير المرئية Zero-Width + فحص المتجر والرومات
check("sec: zero-width profanity bypass blocked (AR)",
      bot.profanity_hit("ك\u200bس\u200bم\u200bك") is not None
      and bot.profanity_hit("ط\u200dي\u200dز") is not None)
check("sec: zero-width profanity bypass blocked (EN)",
      bot.profanity_hit("f\u200bu\u200bc\u200bk") is not None)
check("sec: zero-width & shortener invite links blocked",
      bot._has_blocked_link("discor\u200bd.gg/abc123")
      and bot._has_blocked_link("https://dsc.gg/raid")
      and bot._has_blocked_link("https://invite.gg/raid"))
# 4) منع حقن GraphQL و Path Traversal في منصات الستريمرز + حد قراءة HTTP
check("sec: _bare_platform rejects GraphQL/path injection",
      bot._bare_platform("twitch", 'evil") { x }') is None
      and bot._bare_platform("kick", "../../admin") is None
      and bot._bare_platform("youtube", "valid_channel") == "@valid_channel"
      and bot._bare_platform("twitch", "ValidUser_1") == "validuser_1")
check("sec: _twitch_probe uses GraphQL variables & _fetch_text caps bytes",
      '"variables": {"login": login}' in src
      and "_MAX_HTTP_BYTES" in src
      and "r.read(_MAX_HTTP_BYTES)" in src)
# 5) Anti-Nuke يراقب أي مستخدم غير مستثنى + webhook_create + فحص TrapAlertView
check("sec: anti-nuke covers webhook_create & non-exempt actors",
      "AuditLogAction.webhook_create" in src
      and "if staff_level(actor" not in nuke_seg)
_trap_ban_seg = src[src.find("async def ban(self, interaction"):src.find("async def handle_spam")]
check("sec: trap alert ban checks target_id and hierarchy",
      "if not target_id" in _trap_ban_seg
      and "staff_level(member) >= staff_level(interaction.user)" in _trap_ban_seg)
# 6) منع أعطال الرسائل الخاصة (DM) على أوامر السيرفر
for _cmd_fn in ("streamer_list_cmd", "streamer_connect_cmd", "streamer_status_cmd",
                "profile_cmd", "leaderboard_cmd", "invites_cmd", "myroom_cmd",
                "announce_cmd", "live_cmd"):
    _pos = src.find(f"async def {_cmd_fn}(")
    _hdr = src[max(0, _pos - 600):_pos + 450]
    check(f"dm-guard: {_cmd_fn} has guild_only + guild None check",
          "@app_commands.guild_only()" in _hdr
          and ("interaction.guild is None" in _hdr or "if guild is None:" in _hdr))
# 7) أقفال التزامن + منع السباق (Lockdown, Tickets, Deals, Smart Rooms)
check("concurrency: lockdown uses per-guild asyncio.Lock",
      "_LOCKDOWN_LOCKS" in src
      and "async with lock:" in src[src.find("async def start_lockdown"):src.find("async def _start_lockdown_inner")]
      and "async with lock:" in src[src.find("async def end_lockdown"):src.find("async def _end_lockdown_inner")])
check("concurrency: ticket/deal/smart/tv inflight & closing guards",
      "_USER_CREATE_INFLIGHT" in src
      and "_CLOSING_CHANNELS" in src
      and "TEMP_VOICE_COOLDOWN" in src)
# 8) تفادي مهلة 3 ثواني في الأوامر والأزرار البطيئة
for _fn_nm in ("announce_cmd", "profile_cmd", "live_cmd",
               "_set_nation", "_set_games", "_create_ticket", "_create_deal_ticket"):
    _p = src.find(f"async def {_fn_nm}(")
    check(f"3s-timeout: {_fn_nm} defers interaction",
          "interaction.response.defer(" in src[_p:_p + 2000])
# 9) أداء قاعدة البيانات: busy_timeout + الفهارس الثانوية + النسخ الاحتياطي غير المحظور
_pragmas_ok = (
    bot._db.execute("PRAGMA busy_timeout").fetchone()[0] >= 5000
    and bot._db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
)
_indexes = {r[0] for r in bot._db.execute(
    "SELECT name FROM sqlite_master WHERE type='index'")}
check("perf-db: WAL + busy_timeout>=5000 + 12 secondary indexes",
      _pragmas_ok and {
          "idx_services_msg", "idx_services_seller", "idx_deals_channel",
          "idx_deals_buyer", "idx_warnings_user", "idx_xp_rank",
          "idx_xp_month_rank", "idx_smart_chat",
          "idx_smart_owner", "idx_temp_voices_ch", "idx_vouches_seller",
          "idx_invite_stats_top",
      }.issubset(_indexes))
# 10) عدم تجميد Event Loop (make_rank_card + backup + memory_janitor)
check("perf-async: make_rank_card & backups offloaded via asyncio.to_thread",
      "def _render_rank_card_sync(" in src
      and "asyncio.to_thread(\n        _render_rank_card_sync" in src
      and "asyncio.to_thread(_sqlite_backup_sync" in src)
# اختبار حي لمنظّف الذاكرة
_now_t = bot.time.time()
bot.XP_COOLDOWN[(999999, 1)] = _now_t - 99999
bot.SPAM_MARKS.setdefault(999999, {})[1] = _now_t - 999999
bot.AUTO_SLOW_BUF[999999] = [_now_t - 9999]
_pruned = bot.prune_memory_caches()
_hook_seg = src[src.find("async def setup_hook"):src.find("bot = SamBot()")]
check("perf-mem: prune_memory_caches evicts stale entries & task started",
      _pruned >= 3
      and (999999, 1) not in bot.XP_COOLDOWN
      and 999999 not in bot.SPAM_MARKS
      and 999999 not in bot.AUTO_SLOW_BUF
      and "memory_janitor_task.start()" in _hook_seg)
# 11) استقرار التنظيف والـ Docker WAL-safe backup
check("ops: on_command_error silences CommandNotFound & SamBot.close checkpoints WAL",
      "async def on_command_error(" in src
      and "commands.CommandNotFound" in src
      and "PRAGMA wal_checkpoint(TRUNCATE)" in src)
check("ops: smart_reconcile guarded by _BOOT_RECONCILED & SMART_MIN_LIFE",
      "_BOOT_RECONCILED" in src
      and 'time.time() - room["created_at"] >= C.SMART_MIN_LIFE' in src)
_dc_txt = open(os.path.join(HERE, "docker-compose.yml"), encoding="utf-8").read()
check("ops: docker-compose uses WAL-safe sqlite3 .backup instead of raw cp",
      "sqlite3 /data/clan_brothers.db" in _dc_txt and ".backup" in _dc_txt
      and "cp /data/clan_brothers.db" not in _dc_txt)

# ─── 22. منظومة روومات الألعاب الذكية عند الطلب (Dynamic Game Rooms) ───
print("═══ 22) منظومة روومات الألعاب الذكية عند الطلب (5 أوضاع + 8 ميزات + 10ث) ═══")
check("gamerooms: config channels CH_GAME_PLAY & CH_GAME_JOIN + specs",
      C.CH_GAME_PLAY in C.CHANNEL_SPECS and C.CH_GAME_JOIN in C.CHANNEL_SPECS)
check("gamerooms: 5 modes (general, squad, trio, duo, solo) + 10s grace + 5m call cooldown",
      set(C.GAME_ROOM_MODES.keys()) == {"general", "squad", "trio", "duo", "solo"}
      and C.GAME_ROOM_EMPTY_GRACE == 10
      and C.GAME_ROOM_CALL_COOLDOWN == 300
      and C.GAME_ROOM_RENAME_MAX == 2 and C.GAME_ROOM_RENAME_WINDOW == 600
      and C.GAME_ROOM_KNOCK_COOLDOWN >= 30)
check("gamerooms: mode limits accurate per game",
      bot._gr_mode_limit("VALORANT", "general") == 0
      and bot._gr_mode_limit("VALORANT", "squad") == 5
      and bot._gr_mode_limit("PUBG MOBILE", "squad") == 4
      and bot._gr_mode_limit("VALORANT", "trio") == 3
      and bot._gr_mode_limit("VALORANT", "duo") == 2
      and bot._gr_mode_limit("VALORANT", "solo") == 1)
check("gamerooms: SQLite tables & indexes created",
      {"game_rooms", "game_room_presets"}.issubset(
          {r[0] for r in bot._db.execute("SELECT name FROM sqlite_master WHERE type='table'")})
      and {"idx_game_rooms_guild", "idx_game_rooms_owner"}.issubset(_indexes))
check("gamerooms: persistent views & cleanup task registered in setup_hook",
      all(x in _hook_seg for x in (
          "GameHubPanelView()", "GameRoomPanelView()",
          "GameKnockApproveView()", "game_room_cleanup.start()")))
check("gamerooms: wired in run_setup, run_fixperms, wipe, voice, presence, leave, ready",
      "C.CH_GAME_PLAY" in setup_seg and "C.CH_GAME_JOIN" in setup_seg
      and 'upsert_panel(\n                guild, game_play_ch, "game_hub"' in setup_seg
      and "C.CH_GAME_PLAY" in fix_seg
      and "game_rooms" in wipe_seg and "game_room_presets" in wipe_seg
      and "handle_game_join_voice(" in src
      and "game_voice_track(member, before, after)" in src
      and "game_presence_track(before, after)" in src
      and "game_owner_left_guild(member)" in src
      and "game_rooms_reconcile(g)" in src)
# اختبار حي لحد تغيير الاسم (مرتين فقط كل 10 دقائق)
_test_cid = 88888881
bot._GR_RENAME_TS.pop(_test_cid, None)
_ok1, _ = bot._gr_can_rename(_test_cid)
bot._gr_record_rename(_test_cid)
_ok2, _ = bot._gr_can_rename(_test_cid)
bot._gr_record_rename(_test_cid)
_ok3, _w3 = bot._gr_can_rename(_test_cid)
bot._GR_RENAME_TS.pop(_test_cid, None)
check("gamerooms: rename rate limit enforces max 2 per 10 min",
      _ok1 is True and _ok2 is True and _ok3 is False and _w3 > 0)
# اختبار حي لحفظ واسترجاع Preset (نفس آخر روم)
bot._gr_save_preset(999888, 777666, "VALORANT", "🎯", "duo", "🎯 Ranked")
_pr = bot._gr_get_preset(999888, 777666)
bot._db.execute("DELETE FROM game_room_presets WHERE guild_id=999888")
bot._db.commit()
check("gamerooms: saved preset persists & reloads cleanly",
      _pr is not None and _pr["game"] == "VALORANT" and _pr["mode"] == "duo")
# اختبار حي لاكتشاف اللعبة من Presence + مطابقة الأسماء الواقعية
check("gamerooms: game activity matching works",
      bot._gr_match_game_name("VALORANT") == ("🎯", "Valorant")
      and bot._gr_match_game_name("Grand Theft Auto V") == ("🚗", "GTA V")
      and bot._gr_match_game_name("EA SPORTS FC 25") == ("⚽", "EA Sports FC")
      and bot._gr_match_game_name("Elden Ring") == ("🎮", "Elden Ring"))
# اختبار أمان البلوك ضد الإدارة + عدم منح manage_channels/move/mute للمالك
_gr_blk_seg = src[src.find("class GameBlockSelectView"):src.find("class GameTransferSelectView")]
_gr_ow_seg = src[src.find("def _gr_build_overwrites"):src.find("async def _gr_apply_status")]
check("gamerooms: block protects staff & owner gets no raw manage_channels/move/mute",
      "staff_level(target) >= 2" in _gr_blk_seg
      and "_is_exempt(guild, target)" in _gr_blk_seg
      and "manage_channels=True" not in _gr_ow_seg[_gr_ow_seg.find("if owner:"):]
      and "move_members=True" not in _gr_ow_seg[_gr_ow_seg.find("if owner:"):]
      and "mute_members=True" not in _gr_ow_seg[_gr_ow_seg.find("if owner:"):])
# اختبار أنشطة ديسكورد خالية من القمار + أمر /gameroom
check("gamerooms: voice activities safe (no gambling) & /gameroom command exists",
      all(k not in ("poker", "blackjack", "casino") for k, _, _, _ in C.VOICE_ACTIVITIES)
      and len(C.VOICE_ACTIVITIES) >= 5
      and "async def gameroom_cmd(" in src)
# اختبار تنظيم لوحة التحكم (صفين فقط: 4 أزرار منها «📣 نادي لاعبين» بكولداون وAllowedMentions + قائمة منسدلة واحدة)
_gr_panel_seg = src[src.find("class GameRoomPanelView"):src.find("class GameModeSwitchView")]
check("gamerooms: clean 2-row control panel (4 buttons + call-squad cooldown/AllowedMentions + 1 dropdown)",
      _gr_panel_seg.count("@discord.ui.button(") == 4
      and _gr_panel_seg.count("@discord.ui.select(") == 1
      and 'custom_id="grp_call"' in _gr_panel_seg
      and "C.GAME_ROOM_CALL_COOLDOWN" in _gr_panel_seg
      and "everyone=False, users=False" in _gr_panel_seg
      and "roles=[game_role] if game_role else False" in _gr_panel_seg)
# التأكد من أن كل أسماء الرومات واضحة بالعربي والإنجليزي وخالية من اختصار LFG
_all_ch_names = [
    C.CH_RULES, C.CH_VERIFY, C.CH_WELCOME, C.CH_ROLES, C.CH_TRAP,
    C.CH_ANNOUNCE, C.CH_LEVELUP, C.CH_CHAT, C.CH_INTRO,
    C.CH_MEDIA, C.CH_SUGGESTIONS, C.CH_CLAN_CHAT,
    C.CH_STREAM_YOUTUBE, C.CH_STREAM_KICK, C.CH_STREAM_TIKTOK,
    C.CH_STREAM_FACEBOOK, C.CH_STREAM_TWITCH,
    C.CH_VOICE_MAIN, C.CH_AFK, C.CH_TEMP_VOICE,
    C.CH_SHOP, C.CH_TICKETS, C.CH_SMART_ROOM, C.CH_ADMIN, C.CH_ADMIN_ROOMS,
    C.CH_PUNISH_LOG, C.CH_SERVER_LOG, C.CH_ADMIN_VOICE,
    C.CH_GAME_PLAY, C.CH_GAME_JOIN, C.GAM_CHAT, C.GAM_NEWS, C.GAM_CLIPS,
]
check("channel-names: clear AR+EN names with zero 'lfg' jargon",
      all("lfg" not in nm.lower() for nm in _all_ch_names)
      and all(any("\u0600" <= ch <= "\u06FF" for ch in nm) for nm in _all_ch_names))

# ─── 23. تقسيم البثوث بالألوان + قناة الرتب المقفولة + لوحة إدارة الرومات + التنسيق ───
print("═══ 23) البثوث الملوّنة الـ5 + الرتب الذكية + إدارة الرومات + تنسيق ديسكورد ═══")
check("streams: 5 platform channels & exact colors (YT red, Kick green, TikTok black, FB blue, Twitch purple)",
      C.PLATFORM_COLORS["youtube"] == 0xFF0000
      and C.PLATFORM_COLORS["kick"] == 0x53FC18
      and C.PLATFORM_COLORS["tiktok"] == 0x111111
      and C.PLATFORM_COLORS["facebook"] == 0x1877F2
      and C.PLATFORM_COLORS["twitch"] == 0x9146FF
      and len(C.STREAM_PLATFORM_CHANNELS) == 5
      and all(ch in C.CHANNEL_SPECS for ch in C.STREAM_PLATFORM_CHANNELS)
      and "C.PLATFORM_COLORS.get" in src and "C.PLATFORM_CHANNELS.get" in src)
check("roles: GAMER_ROLE self-toggle; Streamer & Girls application-only; no game-name roles in setup",
      hasattr(C, "GAMER_ROLE") and C.GAMER_ROLE in C.ROLE_HIERARCHY
      and 'custom_id="role_gamer_toggle"' in src
      and 'custom_id="role_apply_streamer"' in src
      and 'custom_id="role_apply_girls"' in src
      and "GamesSelect()" not in src[src.find("class GamesPanelView"):src.find("async def _toggle_alert_role")]
      and "C.game_role_name(e, gn)" not in setup_seg)
check("chat: unified general chat only (no separate english-chat in setup) & no find-team room",
      "ensure_text(guild, gen, C.CH_ENGLISH_CHAT" not in setup_seg
      and "ensure_text(guild, gcat, C.GAM_LFG" not in setup_seg
      and "C.GAM_NEWS" in setup_seg and C.GAM_NEWS in C.READONLY_CHANNELS)
check("admin-rooms: CH_ADMIN_ROOMS in setup & fixperms + full wizard/modals/media support",
      C.CH_ADMIN_ROOMS in C.CHANNEL_SPECS
      and "C.CH_ADMIN_ROOMS" in setup_seg and "C.CH_ADMIN_ROOMS" in fix_seg
      and all(cls in src for cls in (
          "class AdminRoomManagerView", "class AdminRoomWizardView",
          "class AdminCreateRoomModal", "class AdminEditRoomActionsView",
          "class AdminPostContentModal", "class AdminDeleteConfirmView"))
      and '"media_channels"' in src)
_sc = C.format_discord_showcase("Valorant Hub", "نقطة أولى\nنقطة ثانية", color=0xFF0000, subtitle="مقدمة")
check("formatting: to_bold_unicode & format_discord_showcase produce rich Discord formatting",
      C.to_bold_unicode("Clan") == "𝗖𝗹𝗮𝗻"
      and _sc.color.value == 0xFF0000
      and "-#" in _sc.description and "> **" in _sc.description
      and all("𝗚" in C.CAT_GAMING and "𝗦" in C.CAT_OPS for _ in (0,)))
check("formatting: proper English capitalization & beautified bold channel names",
      C.proper_english_case("youtube & tiktok & general chat") == "YouTube & TikTok & General Chat"
      and C.beautify_channel_name("valorant news") == "𝗩𝗮𝗹𝗼𝗿𝗮𝗻𝘁-𝗡𝗲𝘄𝘀"
      and "𝗬𝗼𝘂𝗧𝘂𝗯𝗲" in C.CH_STREAM_YOUTUBE
      and "𝗧𝗶𝗸𝗧𝗼𝗸" in C.CH_STREAM_TIKTOK
      and "𝗚𝗲𝗻𝗲𝗿𝗮𝗹-𝗖𝗵𝗮𝘁" in C.CH_CHAT
      and "𝗙𝗼𝘂𝗻𝗱𝗲𝗿" in C.FOUNDER_ROLE)

print("═══ 24) تدقيق الرتب والقنوات والصلاحيات والترقية الذكية ═══")
# 1) كل الرتب المعرّفة في SPECIAL_ROLE_DEFS و STAFF_ROLE_DEFS موجودة في ROLE_HIERARCHY
_all_def_roles = [d[0] for d in C.STAFF_ROLE_DEFS] + [d[0] for d in C.SPECIAL_ROLE_DEFS]
check("audit: every defined role is in ROLE_HIERARCHY",
      set(_all_def_roles) == set(C.ROLE_HIERARCHY))
# 2) فصل صلاحيات الإدارة العليا: Head Admin بدون manage_guild، ودعم فني بدون manage_messages شامل
_ha_perms = [d[3] for d in C.STAFF_ROLE_DEFS if d[0] == C.HEAD_ADMIN_ROLE][0]
_cf_perms = [d[3] for d in C.STAFF_ROLE_DEFS if d[0] == C.CO_FOUNDER_ROLE][0]
_sup_perms = [d[3] for d in C.STAFF_ROLE_DEFS if d[0] == C.SUPPORT_ROLE][0]
_mod_perms = [d[3] for d in C.STAFF_ROLE_DEFS if d[0] == C.MODERATOR_ROLE][0]
check("audit: staff role permission ladder separated cleanly",
      "manage_guild" in _cf_perms and "manage_guild" not in _ha_perms
      and "manage_threads" in _ha_perms and "deafen_members" in _mod_perms
      and "manage_messages" not in _sup_perms)
# 3) الترقية الذكية عبر NFKD تطابق الأسماء القديمة العادية مع Bold Unicode الجديدة بدون تكرار
check("audit: NFKD smart matching bridges ASCII <-> Bold Unicode seamlessly",
      C.normalize_discord_name("👑 ┇ المؤسس · Founder") == C.normalize_discord_name(C.FOUNDER_ROLE)
      and C.normalize_discord_name("💬・general-chat-الشات-العام") == C.normalize_discord_name(C.CH_CHAT)
      and C.normalize_discord_name("🔴・youtube-بثوث-يوتيوب") == C.normalize_discord_name(C.CH_STREAM_YOUTUBE)
      and C.normalize_discord_name("🛠️・manage-rooms-إدارة-الرومات") == C.normalize_discord_name(C.CH_ADMIN_ROOMS))
# 4) قنوات الميديا واللقطات تعطي attach_files للموثقين، وشات الكلان سري، وفويس الإدارة مخفي، وAFK صامت
_fix_seg2 = src[src.find("async def run_fixperms"):src.find("async def create_streamer_hub")]
check("audit: media attach_files + secret clan chat + private admin voice + silent AFK",
      "def media_ows(" in src and "attach_files=True" in src[src.find("def media_ows"):src.find("def clan_chat_ows")]
      and "overwrites=media_ows(guild)" in setup_seg
      and "overwrites=clan_chat_ows(guild)" in setup_seg and "overwrites=clan_chat_ows(guild)" in _fix_seg2
      and "overwrites=ops_all_ows" in setup_seg and "C.CH_ADMIN_VOICE" in _fix_seg2
      and "afk_voice_ows(guild)" in setup_seg and "afk_voice_ows(guild)" in _fix_seg2
      and "speak=False" in src[src.find("def afk_voice_ows"):src.find("async def ensure_category")])
# 5) التذاكر تسمح برفع الصور للعضو، و GRANTABLE بلا ENGLISH_ROLE، و CH_ADMIN_ROOMS للمشرف+ فقط
_tk_seg = src[src.find("async def _create_ticket"):src.find("XP_COOLDOWN = {}")]
check("audit: tickets attach_files + clean GRANTABLE + admin rooms mod-only",
      "attach_files=True" in _tk_seg
      and C.ENGLISH_ROLE not in bot.GRANTABLE
      and "min_level=3" in setup_seg and "min_level=3" in _fix_seg2
      and "mentionable=False" in src[src.find("async def create_streamer_hub"):src.find("async def create_streamer_hub") + 1400])

print("═══ 25) سياسة صفر إزعاج + قفل المنشن + صلاحيات التذاكر والميديا والفويس ═══")
# 1) AllowedMentions الافتراضي على مستوى البوت كله (everyone=False, roles=False, replied_user=False)
_init_seg = src[src.find("class SamBot"):src.find("async def setup_hook")]
check("zero-noise: SamBot default AllowedMentions blocks everyone & roles",
      "allowed_mentions=discord.AllowedMentions(" in _init_seg
      and "everyone=False" in _init_seg
      and "roles=False" in _init_seg
      and "replied_user=False" in _init_seg)
# 2) منع @everyone/@here فورًا + AutoMod rule + حد أقصى 3 منشن للأشخاص
check("zero-noise: @everyone/@here guard + AutoMod keyword rule + max 3 mentions",
      "async def handle_everyone_here_guard(" in src
      and "handle_everyone_here_guard(message, member)" in src
      and "handle_everyone_here_guard(after, member)" in src
      and '"*@everyone*", "*@here*"' in setup_seg
      and C.SPAM_MENTION_MAX_ALLOWED == 3
      and C.SPAM_MENTION_COUNT == 4)
# 3) إزالة mention_everyone من الستريمر + زر/أمر البوت المقيّد بـ roles=[fr] فقط
_st_hub_seg = src[src.find("async def create_streamer_hub"):src.find("async def remove_streamer_hub")]
check("zero-noise: streamer has no mention_everyone; bot pings fan role only via button/live",
      "mention_everyone=True" not in _st_hub_seg
      and "mention_everyone=False" in _st_hub_seg
      and "class StreamerLiveButtonView" in src
      and "roles=[fr] if fr else False" in src)
# 4) الدعم الفني يمتلك manage_messages داخل التذاكر والصفقات فقط + قفل TTS/Soundboard/private threads
_deal_seg = src[src.find("async def _create_deal_ticket"):src.find("class ServiceOrderModal")]
check("zero-noise: Support gets manage_messages inside tickets/deals + TTS/Soundboard locked",
      "support_manage=True" in _tk_seg
      and "support_manage=True" in _deal_seg
      and "use_soundboard=False" in src
      and "send_tts_messages=False" in src
      and "create_private_threads=False" in src)
# 5) TempVoice يسمح لباقي السكواد بالكتابة في شات الفويس + قفل mention_everyone
_tv_idx = src.find("class TempVoiceNameModal")
_tv_seg2 = src[max(0, _tv_idx - 2500):_tv_idx]
check("zero-noise: TempVoice lets squad chat while blocking @everyone/TTS/Soundboard",
      "verified_ows(guild, send=True)" in _tv_seg2
      and ("mention_everyone=False" in _tv_seg2 or "_ZERO_NOISE_MEMBER_LOCK" in _tv_seg2))
# 6) end_lockdown يحرس media_ows و clan_chat_ows و READONLY_CHANNELS
_end_seg3 = src[src.find("async def _end_lockdown_inner"):src.find("class LockdownEndView")]
check("zero-noise: end_lockdown preserves media_ows, clan_chat_ows & readonly rooms",
      "clan_chat_ows(guild)" in _end_seg3
      and "media_ows(guild)" in _end_seg3
      and "readonly_norms" in _end_seg3)
# 7) فلتر الميديا يقبل دومينات الصور/الفيديو الموثوقة عبر hostname فقط ويرفض الروابط المشبوهة والمهربة
check("zero-noise: media filter uses urlparse.hostname strictly & rejects spoofed/mixed links",
      bot._is_allowed_media_url("https://youtu.be/dQw4w9WgXcQ") is True
      and bot._is_allowed_media_url("https://clips.twitch.tv/Clip123") is True
      and bot._is_allowed_media_url("https://i.imgur.com/pic.png") is True
      and bot._is_allowed_media_url("https://evil.xyz/youtube.com/watch?v=1") is False
      and bot._is_allowed_media_url("https://evil.xyz/?ref=youtube.com") is False
      and bot._is_allowed_media_url("https://evil.xyz/fake.png") is False
      and bot._is_allowed_media_url("https://youtu.be/abc https://evil.xyz/spam") is False
      and bot._is_allowed_media_url("سلام عليكم يا شباب") is False)
# 8) قفل use_external_apps و send_polls على الأعضاء العاديين + قفل شات الفويس عن اللي برّه عند القفل/الامتلاء
check("zero-noise: external apps & polls locked + voice chat restricted when locked/solo/full",
      "send_polls" not in C.EVERYONE_SAFE_PERMS
      and "use_external_apps" not in C.EVERYONE_SAFE_PERMS
      and bot._ZERO_NOISE_MEMBER_LOCK["use_external_apps"] is False
      and bot._ZERO_NOISE_MEMBER_LOCK["send_polls"] is False
      and "def _tv_build_overwrites(" in src
      and "chat_restricted = is_closed or is_full" in src
      and "chat_restricted = locked or is_full" in src)
# 9) فحص جاهزية الإطلاق (Knock + Persistence + Onboarding + SQLite & Tasks stability)
_reconcile_seg = src[src.find("async def game_rooms_reconcile"):src.find("class GameHubPanelView")]
_knock_seg = src[src.find("class GameKnockApproveView"):src.find("class GameRoomPanelView")]
_captcha_seg = src[src.find("class CaptchaModal"):src.find("class AskCodeView")]
check("pre-launch: knock auto-expands full/solo + reconcile transfers owner + onboarding defer + SQLite 15s + stats 360s",
      'user_limit=room["limit_n"]' in _knock_seg
      and 'room["owner_id"] not in {m.id for m in humans}' in _reconcile_seg
      and "await interaction.response.defer(ephemeral=True)" in _captcha_seg
      and "C.CH_GAME_PLAY" in _captcha_seg
      and "PRAGMA busy_timeout=15000" in src
      and "timeout=15.0" in src
      and C.STATS_INTERVAL >= 360)
# 10) التعديلات النهائية قبل التشغيل (إزالة البطولات والاستطلاع اليومي + قناة ستريمر واحدة + مصيدة صريحة + /announce 4+ + حماية grp_call)
_st_create_seg = src[src.find("async def create_streamer_hub"):src.find("async def remove_streamer_hub")]
_st_remove_seg = src[src.find("async def remove_streamer_hub"):src.find("async def refresh_streamer_select")]
_trap_emb = C.trap_warning_embed()
check("final-polish: single-channel streamer under CAT_CLAN + ideas thread + safe remove + clear trap + /announce L4+ + no gamer ping",
      "find_category(guild, C.CAT_CLAN)" in _st_create_seg
      and 'create_thread(' in _st_create_seg
      and "💡 أفكار المحتوى" in _st_create_seg
      and "slowmode_delay=5" in _st_create_seg
      and "cat.id != clan_cat.id" in _st_remove_seg
      and "مصيدة أمنية" in (_trap_emb.description or "")
      and "honeypot" in (_trap_emb.description or "").lower()
      and "بدون ما تكتب حاجة" in (_trap_emb.description or "")
      and "@need_level(4)" in src[src.find('name="announce"'):src.find("async def announce_cmd")]
      and "C.GAMER_ROLE" in src[src.find("async def call_btn"):src.find("class GameModeSwitchView")])
# 11) منع تكرار أوامر Slash بين Global و Guild عند تشغيل/إيقاف GUILD_ID
check("slash-sync: deduplicates global vs guild commands automatically",
      "bulk_upsert_global_commands(self.application_id, [])" in hook
      and "bulk_upsert_guild_commands(bot.application_id, g.id, [])" in src)
# 12) ترتيب البثوث في القمة + ترقية أسماء الرتب والأقسام تلقائيًا بدون تكرار
check("layout-roles: streams-only top category + legacy role/category auto-migration + channel ordering",
      C.MAIN_CATEGORIES[2] == C.CAT_STREAMS
      and len(C.LEGACY_ROLE_RENAMES) >= 15
      and "LEGACY_ROLE_RENAMES" in setup_seg
      and "LEGACY_CATEGORY_RENAMES" in setup_seg
      and "await _order_channels(" in setup_seg)
# 13) رتبة البوتات التلقائية + تثبيت ID المالك الرسمي (542790662609698846)
check("owner-and-bots: BOTS_ROLE auto-assigned & OWNER_IDS 542790662609698846 has Level 5 + full exempt",
      542790662609698846 in C.OWNER_IDS
      and C.BOTS_ROLE in C.ROLE_HIERARCHY
      and any(r[0] == C.BOTS_ROLE and r[2] is True for r in C.SPECIAL_ROLE_DEFS)
      and "C.BOTS_ROLE" in setup_seg
      and "member.id in C.OWNER_IDS" in src
      and "if member.bot:" in src[src.find("async def on_member_join"):src.find("async def on_member_remove")])
# 14) أمر /update للتحديث الحي المباشر على السيرفر المبني مسبقًا بدون مسح
check("live-update: /update command upgrades roles/categories/channels/bots/panels in-place",
      'name="update"' in src
      and "async def run_live_update(" in src
      and "bulk_channel_update(" in src
      and "await _bulk_order_positions(" in src[src.find("async def run_live_update"):src.find("async def update_cmd")]
      and "LEGACY_ROLE_RENAMES" in src[src.find("async def run_live_update"):src.find("async def update_cmd")]
      and "C.BOTS_ROLE" in src[src.find("async def run_live_update"):src.find("async def update_cmd")]
      and "C.CH_CLAN_CHAT" in src[src.find("async def run_live_update"):src.find("async def update_cmd")])

# ═══════════════════════════════════════════════════════════
print("\n" + "═" * 56)
print(f"النتيجة: {len(PASSED)} ناجح ✅ | {len(FAILED)} فاشل ❌")
if FAILED:
    print("فاشل:", ", ".join(FAILED))
print("═" * 56)
sys.exit(1 if FAILED else 0)
