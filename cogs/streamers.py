"""Streamers subsystem; shared services are injected without opening a DB."""
import asyncio
import logging
import os
import re
import sqlite3
import ssl
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config as C
import runtime_cache

log = logging.getLogger(__name__)
_TLS = ssl.create_default_context()


class _SameOriginHTTPSRedirect(urllib.request.HTTPRedirectHandler):
    """إعادة توجيه مقيّدة للجلب الخارجي: https فقط وبنفس المضيف، بحد 3 قفزات.

    سلوك urllib الافتراضي يتبع أي إعادة توجيه حتى نطاق آخر؛ هذا المعالج يفشل
    مغلقًا (HTTPError) عند أي قفزة خارج الأصل أو نحو http — فشل الفحص يُعامل
    كمعدل فاشل عادي في حلقة المراقبة (STREAM_FAILS) بلا سلوك جديد.
    """

    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        origin = urllib.parse.urlsplit(req.full_url)
        target = urllib.parse.urlsplit(newurl)
        if (origin.scheme != "https" or target.scheme != "https"
                or target.netloc.lower() != origin.netloc.lower()):
            raise urllib.error.HTTPError(
                newurl, code,
                f"redirect outside origin blocked: {target.netloc or '?'}", headers, fp)
        redirect_count = getattr(req, "_cb_redirect_count", 0) + 1
        if redirect_count > self.max_redirections:
            raise urllib.error.HTTPError(newurl, code, "too many redirects", headers, fp)
        new_request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_request is not None:
            new_request._cb_redirect_count = redirect_count
        return new_request


_FETCH_OPENER = urllib.request.build_opener(
    _SameOriginHTTPSRedirect(), urllib.request.HTTPSHandler(context=_TLS))

# ── L16: معرّف عميل GQL العام بتاع موقع تويتش (مش سر) — المشغّل يقدر يحدّد نسخته
# الخاصة من متغير البيئة TWITCH_GQL_CLIENT_ID بدل الافتراضي بتاع موقعهم. ──
TWITCH_GQL_CLIENT_ID = os.environ.get(
    "TWITCH_GQL_CLIENT_ID", "kimne78kx3ncx6brgo4mv6wki5h1ko")

# ── M14: سقف الفحوصات المتزامنة داخل كل دورة + سقف كاش المواعيد/الفشل.
# كاش 1024 كان بيكسر جدولة الفحص لما يكتمل بصمت، فبرفعناه لـ 8192 مع إزالة
# الأقدم تلقائيًا عبر runtime_cache.bounded_store. ──
STREAM_POLL_CONCURRENCY = 8
STREAM_CACHE_MAX = 8192

# ── M15: منشن رتبة المتابعين مسموح بس لو حجم الرتبة صغير أو الاسم متطابق
# مع نمط رتب المتابعين اللي بينشئها البوت (bot.py: 💖・محبي-…-0000｜Fans). ──
FOLLOW_MENTION_MAX_MEMBERS = 30
_FOLLOW_ROLE_NAME_RX = re.compile(r"^💖・محبي-.+-\d{4}｜Fans$")

# ── H17: معرّف فيديو يوتيوب سليم فقط (يحمي روابط الصور المصغّرة من قيم غريبة). ──
_YT_VIDEO_ID_RX = re.compile(r"^[A-Za-z0-9_\-]{6,20}$")

# ── H20: علم «البث واقف على مهلة منتهية» في الذاكرة فقط (بدون تعديل مخطط القاعدة).
# بيتصفّر بس بعد تأكيد أوفلاين حقيقي من فحص المنصة أو بعد إعلان جديد ناجح. ──
_STALE_LIVE: dict[tuple[int, int, str], bool] = {}


def _safe_external_text(value, *, limit: int, collapse: bool = True) -> str:
    """تنظيف نص خارجي (عنوان بث/اسم صانع) قبل دخوله إيمبد: طي الأسطر الجديدة
    كي ما تكسرش بنية الرسالة + تهريب الماركداون + قص الطول على الحد المطلوب (H17)."""
    text = str(value or "").strip()
    if collapse:
        text = " ".join(text.splitlines()).strip()
    text = discord.utils.escape_markdown(text)
    if limit and limit > 0:
        text = text[:limit]
    return text.strip()


def _yt_video_id_ok(video_id) -> bool:
    """قبول معرّفات فيديو يوتيوب السليمة فقط قبل بناء أي رابط صورة/تشغيل (H17)."""
    return bool(_YT_VIDEO_ID_RX.match(str(video_id or "")))


def _mark_stale_live(due_key: tuple[int, int, str]) -> bool:
    """H20: تعليم صف البث stale بعد انتهاء المهلة وهو مازال لايف — الحالة في القاعدة
    تفضل is_live=1 وما بنعيدش الإعلان، والتصفير بيحصل بس بعد تأكيد أوفلاين حقيقي."""
    if _STALE_LIVE.get(due_key):
        return False
    runtime_cache.bounded_store(_STALE_LIVE, due_key, True, max_entries=STREAM_CACHE_MAX)
    return True


def _follow_role_mention_ok(guild, role) -> bool:
    """M15: التحقق من رتبة المتابعين قبل المنشن — لازم تكون موجودة فعلًا في السيرفر،
    وحجمها ≤ الحد الآمن أو مطابقة لنمط رتب المتابعين المعروفة؛ غير كده بنمنع المنشن."""
    if role is None:
        return False
    getter = getattr(guild, "get_role", None)
    resolved = getter(getattr(role, "id", None)) if callable(getter) else None
    if resolved is None:
        return False
    size = len(getattr(resolved, "members", ()) or ())
    name = getattr(resolved, "name", "") or ""
    return size <= FOLLOW_MENTION_MAX_MEMBERS or bool(_FOLLOW_ROLE_NAME_RX.match(name))


class _Runtime:
    def __init__(self, bindings):
        self._bindings = bindings

    def __getattr__(self, name):
        try:
            return self._bindings[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _make_components(runtime, _SafeView, _SafeModal):
    """Bind shared state and Safe UI classes lazily."""
    def _streamer_channel_id(guild_id: int, user_id: int,
                             platform: str, kind: str = "live") -> int | None:
        row = runtime._db.execute(
            "SELECT channel_id FROM streamer_channels "
            "WHERE guild_id=? AND user_id=? AND platform=? AND kind=? AND active=1",
            (guild_id, user_id, platform, kind),
        ).fetchone()
        return int(row[0]) if row else None


    def _streamer_platform_state(guild_id: int, user_id: int, platform: str):
        row = runtime._db.execute(
            "SELECT is_live, auto_live, live_until, last_video_id "
            "FROM streamer_platform_state WHERE guild_id=? AND user_id=? AND platform=?",
            (guild_id, user_id, platform),
        ).fetchone()
        return row or (0, 0, 0.0, None)


    def _refresh_streamer_live_summary(guild_id: int, user_id: int) -> None:
        states = runtime._db.execute(
            "SELECT platform,is_live,auto_live,live_until,last_video_id "
            "FROM streamer_platform_state WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        ).fetchall()
        live = [row for row in states if row[1]]
        order = {platform: index for index, platform in enumerate(C.PLATFORM_META)}
        live.sort(key=lambda row: order.get(row[0], 999))
        youtube_state = next((row for row in states if row[0] == "youtube"), None)
        runtime._db.execute(
            "UPDATE streamers SET is_live=?, auto_live=?, live_platform=?, live_until=?, last_video_id=? "
            "WHERE guild_id=? AND user_id=?",
            (int(bool(live)), int(any(row[2] for row in live)),
             live[0][0] if live else None,
             max((float(row[3] or 0) for row in live), default=0.0),
             youtube_state[4] if youtube_state else None, guild_id, user_id),
        )


    async def _publish_live_alert(guild: discord.Guild, member: discord.Member | None,
                                  ch: discord.TextChannel, fr: discord.Role | None,
                                  plat: str, safe_url: str | None = None,
                                  stream_title: str | None = None,
                                  viewers: int | None = None,
                                  auto_detected: bool = False,
                                  video_id: str | None = None,
                                  extra_thumb: str | None = None) -> tuple[bool, None]:
        """ينشر التنبيه في قناة هذا الصانع وهذه المنصة فقط، بقالب اللون الذي اختاره."""
        p_em, p_nm = C.PLATFORM_META.get(plat, ("🔴", "YouTube"))
        theme_key = "platform"
        if member is not None:
            def _db_read_theme_row_182(db):
                return db.execute(
                    "SELECT theme_key FROM streamers WHERE guild_id=? AND user_id=?",
                    (guild.id, member.id),
                ).fetchone()
            theme_row = await runtime.connection.run_serialized_async(runtime._db, _db_read_theme_row_182)
            if theme_row and theme_row[0] in C.STREAMER_THEMES:
                theme_key = theme_row[0]
        theme = C.STREAMER_THEMES.get(theme_key, C.STREAMER_THEMES["platform"])
        p_col = theme["color"] or C.PLATFORM_COLORS.get(plat, 0xFF0000)
        sname = member.display_name if member is not None else f"{p_nm} Streamer"
        # M15: منشن رتبة المتابعين بس بعد التحقق من وجودها وحجمها؛ غير كده ننشر بدون منشن.
        if fr is not None and not _follow_role_mention_ok(guild, fr):
            log.warning("رتبة المتابعين %s (%s) غير مؤكدة في السيرفر أو حجمها كبير — النشر بدون منشن",
                        getattr(fr, "name", "?"), getattr(fr, "id", "?"))
            fr = None
        # H17: عنوان البث واسم الصانع نصوص خارجية — تهريب الماركداون + طي الأسطر + قص الطول
        safe_sname = _safe_external_text(sname, limit=32)
        safe_title = _safe_external_text(stream_title, limit=200)
        headline = safe_title or f"{safe_sname} دخل لايف على {p_nm}!"
        desc_lines = [f"### 🎬 **{headline}**"]
        if fr is not None and not auto_detected:
            desc_lines.append(f"> {fr.mention}")
        if isinstance(viewers, int) and viewers > 0:
            desc_lines.append(f"> 👥 المشاهدون الآن: **`{viewers:,}`**")
        # H17/M14: كل رابط بث بيمر بحارس الروابط الآمنة قبل دخول الإيمبد أو الزر
        if safe_url:
            safe_url = runtime._safe_live_url(plat, str(safe_url))
        if safe_url:
            desc_lines.append(f"> ▶️ [**اضغط هنا لمشاهدة البث على {p_nm}**]({safe_url})")
        desc_lines.append(f"-# ✦ بث مباشر على {p_nm} • {'رصد تلقائي' if auto_detected else 'تعال اتفرج معانا'}")

        e = discord.Embed(
            title=f"{p_em} مباشر الآن — {C.beautify_en(p_nm)}",
            description="\n".join(desc_lines),
            color=p_col, timestamp=discord.utils.utcnow())
        if member is not None:
            e.set_author(name=safe_sname, icon_url=member.display_avatar.url)
        if extra_thumb:
            e.set_thumbnail(url=extra_thumb)
        elif plat == "youtube" and _yt_video_id_ok(video_id):
            e.set_thumbnail(url=f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg")
        elif member is not None:
            e.set_thumbnail(url=member.display_avatar.url)
        e.set_footer(text=f"✦ بث {p_nm} • القالب: {theme['label']} ｜ {C.SERVER_NAME}")

        btns = discord.ui.View(timeout=None)
        if safe_url:
            btns.add_item(discord.ui.Button(label=f"▶️ شاهد على {p_nm}", url=safe_url))

        live_png = None
        lbuf = None
        try:
            lbuf = await runtime.make_live_card(
                member, plat,
                stream_title=stream_title or f"{sname} Live on {p_nm}",
                fallback_name=sname,
                theme_color=p_col,
            )
            live_png = lbuf.getvalue()
            e.set_image(url="attachment://live_now.png")
        except Exception:  # noqa: BLE001 - preserve existing behavior
            live_png = None
        finally:
            if lbuf is not None:
                lbuf.close()

        # وجهة النشر الوحيدة لهذه المنصة هي قناة هذا الصانع المخصصة لها.
        file_buffer = runtime.io.BytesIO(live_png) if live_png else None
        file = None
        try:
            file = discord.File(file_buffer, "live_now.png") if file_buffer else None
            await ch.send(
                content=fr.mention if fr else None,
                embed=e,
                file=file,
                view=btns if safe_url else None,
                delete_after=600,  # [إصلاح F-18] تنبيه البث المباشر مؤقت — المنشن يوصل فورًا
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, users=False, roles=[fr] if fr else False))
        except Exception:  # noqa: BLE001 - preserve existing behavior
            return False, None
        finally:
            if file is not None:
                file.close()
            if file_buffer is not None:
                file_buffer.close()

        # لا توجد قنوات عامة منفصلة للمنصات؛ غرفة الصانع هي وجهة البث الوحيدة.
        # إشعار ذكي فوري في حالة البوت على اليمين بأن هناك بثًا مباشرًا الآن
        runtime.push_presence_alert(
            "live",
            f"🔴 {sname[:24]} مباشر الآن على {p_nm}!",
            ttl_seconds=3 * 3600,
            status=discord.Status.dnd,
        )
        return True, None


    class _StreamerGoLiveSelect(discord.ui.Select):
        def __init__(self, owner_id: int, platforms: dict[str, str]):
            options = [
                discord.SelectOption(
                    label=name, value=key, description=str(platforms[key])[:100], emoji=emoji,
                )
                for key, (emoji, name) in C.PLATFORM_META.items()
                if platforms.get(key)
            ]
            super().__init__(
                placeholder="اختر المنصة التي ستبث عليها",
                min_values=1, max_values=1, options=options,
                custom_id="streamer_go_live_platform_select",
            )
            self.owner_id = owner_id

        async def callback(self, interaction: discord.Interaction):
            if (interaction.guild is None or interaction.user.id != self.owner_id
                    or not runtime._is_registered_streamer(interaction.guild_id, self.owner_id)):
                return await interaction.response.send_message(
                    "🔒 اختيار منصة الإعلان متاح لصانع المحتوى صاحب الحساب فقط.", ephemeral=True
                )
            def _db_read_row_301(db):
                return db.execute(
                    "SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
                    (interaction.guild_id, self.owner_id),
                ).fetchone()
            row = await runtime.connection.run_serialized_async(runtime._db, _db_read_row_301)
            current = runtime.json.loads(row[0] or "{}") if row and row[0] else {}
            platform = self.values[0]
            if platform not in C.PLATFORM_META or not current.get(platform):
                return await interaction.response.send_message(
                    "⚠️ الحساب لم يعد مربوطًا. حدّث بيانات منصاتك أولًا.", ephemeral=True,
                )
            if runtime._streamer_channel_id(interaction.guild_id, self.owner_id, platform, "live") is None:
                return await interaction.response.send_message(
                    "⚠️ قناة هذه المنصة غير جاهزة بعد؛ شغّل `/update` أو أبلغ الإدارة.",
                    ephemeral=True,
                )
            await interaction.response.send_modal(runtime.StreamerLiveModal(self.owner_id, platform))


    class StreamerGoLiveView(_SafeView):
        def __init__(self, owner_id: int, platforms: dict[str, str]):
            super().__init__(timeout=120)
            self.add_item(runtime._StreamerGoLiveSelect(owner_id, platforms))


    class StreamerLiveModal(_SafeModal):
        def __init__(self, target_uid: int, platform_key: str):
            super().__init__(title="🔴 إعلان بث مباشر")
            self.target_uid = target_uid
            self.platform_key = platform_key
            self.stream_url = discord.ui.Label(text="رابط البث المباشر (اختياري)", component=discord.ui.TextInput(
                placeholder="https://…",
                required=False,
                max_length=300,
            ))
            self.add_item(self.stream_url)

        async def on_submit(self, interaction: discord.Interaction):
            guild = interaction.guild
            member = interaction.user
            if guild is None or not isinstance(member, discord.Member):
                return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
            if member.id != self.target_uid or not runtime._is_registered_streamer(guild.id, member.id):
                return await interaction.response.send_message(
                    "🔒 إعلان البث متاح لصاحب حساب صانع المحتوى فقط.", ephemeral=True,
                )
            def _db_read_row_346(db):
                return db.execute(
                    "SELECT followers_role_id, platforms FROM streamers WHERE guild_id=? AND user_id=?",
                    (guild.id, member.id),
                ).fetchone()
            row = await runtime.connection.run_serialized_async(runtime._db, _db_read_row_346)
            if not row:
                return await interaction.response.send_message(
                    "❌ لا توجد بيانات صانع محتوى لهذا العضو.", ephemeral=True)
            followers_role_id, plats_json = row
            platforms = runtime.json.loads(plats_json or "{}")
            if self.platform_key not in platforms:
                return await interaction.response.send_message(
                    "⚠️ المنصة لم تعد مرتبطة. حدّث بيانات منصاتك ثم أعد المحاولة.", ephemeral=True)
            now = runtime.time.time()
            _is_live, _auto, live_until, _last_video = runtime._streamer_platform_state(
                guild.id, member.id, self.platform_key)
            if now < live_until:
                return await interaction.response.send_message(
                    f"⏳ متاح الإعلان التالي {C.discord_ts_full(live_until)} (مهلة 4 ساعات لكل منصة).",
                    ephemeral=True,
                )
            ch_id = runtime._streamer_channel_id(guild.id, member.id, self.platform_key, "live")
            ch = guild.get_channel(ch_id) if ch_id else None
            if not isinstance(ch, discord.TextChannel):
                return await interaction.response.send_message(
                    "❌ قناة المنصة غير موجودة؛ أعد مزامنتها باستخدام `/update` أو أبلغ الإدارة.",
                    ephemeral=True,
                )
            raw_url = (self.stream_url.component.value or "").strip()
            safe_url = runtime._safe_live_url(self.platform_key, raw_url) if raw_url else None
            if raw_url and safe_url is None:
                return await interaction.response.send_message(
                    "❌ الرابط غير صالح لهذه المنصة. استخدم رابط HTTPS رسميًا أو اتركه فارغًا.",
                    ephemeral=True,
                )
            flight_key = (guild.id, member.id, self.platform_key)
            if not runtime_cache.bounded_add(
                    runtime._STREAM_PLATFORM_IN_FLIGHT, flight_key, max_entries=4096):
                return await interaction.response.send_message(
                    "⏳ يجري تجهيز إعلان لهذه المنصة بالفعل؛ انتظر لحظة.", ephemeral=True)
            try:
                await interaction.response.defer(ephemeral=True, thinking=True)
                platform_name = C.PLATFORM_META.get(self.platform_key, ("🔴", "YouTube"))[1]
                followers_role = guild.get_role(followers_role_id) if followers_role_id else None
                ok, _ = await runtime._publish_live_alert(
                    guild, member, ch, followers_role, self.platform_key,
                    safe_url=safe_url, auto_detected=False,
                )
                if not ok:
                    return await interaction.followup.send(
                        "⚠️ تعذّر النشر في قناة هذه المنصة؛ تحقّق من صلاحيات البوت.", ephemeral=True)
                try:
                    def _save_manual_live(db):
                        db.execute(
                            "INSERT INTO streamer_platform_state "
                            "(guild_id,user_id,platform,is_live,auto_live,live_until) VALUES(?,?,?,1,0,?) "
                            "ON CONFLICT(guild_id,user_id,platform) DO UPDATE SET "
                            "is_live=1,auto_live=0,live_until=excluded.live_until",
                            (guild.id, member.id, self.platform_key, now + C.LIVE_COOLDOWN_SECONDS),
                        )
                        runtime._refresh_streamer_live_summary(guild.id, member.id)
                        db.commit()

                    await runtime.connection.run_serialized_async(runtime._db, _save_manual_live)
                    # H20: إعلان يدوي جديد ناجح = أي علم stale قديم للمنصة دي بقى ملوش لازمة
                    _STALE_LIVE.pop((guild.id, member.id, self.platform_key), None)
                except Exception:
                    # الإعلان اتنشر فعلًا — منع تكراره بكولداون داخل العملية لحد ما
                    # الحالة تتحفظ؛ فشل الحفظ مش مسموح يرجّع الإعلان نفسه تاني.
                    log.exception("Live announcement state could not be saved after publish")
                    runtime_cache.bounded_store(
                        runtime.STREAM_DUE, (guild.id, member.id, self.platform_key),
                        now + C.LIVE_COOLDOWN_SECONDS, max_entries=STREAM_CACHE_MAX)
                await interaction.followup.send(
                    f"🚀 نُشر إعلان **{platform_name}** في قناته المخصصة لك: {ch.mention}.",
                    ephemeral=True,
                )
            finally:
                runtime._STREAM_PLATFORM_IN_FLIGHT.discard(flight_key)


    @app_commands.command(name="streamer_audit", description="🔎 معاينة سجلات وقنوات صناع المحتوى دون تعديل")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
    async def streamer_audit_cmd(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            creators, channels, truncated = await asyncio.to_thread(
                runtime.streamer_audit.snapshot, C.DB_FILE, interaction.guild.id)
            categories = {category.id for category in interaction.guild.categories}
            text_channels = {channel.id for channel in interaction.guild.text_channels}
            parents = {channel.id: channel.category_id for channel in interaction.guild.text_channels}
            summary = runtime.streamer_audit.summarize(creators, channels, categories, text_channels,
                                               set(C.PLATFORM_META), channel_parents=parents)
        except (sqlite3.Error, OSError, TypeError, ValueError, AttributeError):
            log.exception("Streamer audit failed")
            return await interaction.followup.send(
                "❌ تعذّر فحص سجلات الصنّاع؛ لم نغيّر شيئًا.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        text = ("📺 **معاينة السجلات والكاش فقط**\n"
                f"صنّاع: {summary['creators']}، قنوات نشطة مسجلة: {summary['active_channels']}.\n"
                f"أقسام غير ظاهرة: {summary['category_unavailable']}، قنوات غير ظاهرة: {summary['channel_unavailable']}.\n"
                f"بيانات منصات غير صالحة: {summary['invalid_platforms']}، سجلات قنوات غير صالحة: {summary['invalid_channels']}، "
                f"مراجع قنوات متكررة: {summary['duplicate_channels']}، سجلات بلا صانع في العينة: {summary['orphan_rows']}.\n"
                f"أقسام مشتركة في السجل: {summary['shared_categories']}، قنوات خارج القسم المسجل: {summary['wrong_category']}.\n"
                f"مراجع متوقعة غير نشطة/غير موجودة في العينة: {summary['missing_expected']}، "
                f"قنوات نشطة غير متوقعة: {summary['unexpected_active']}.\n"
                f"{'⚠️ النتائج مقطوعة؛ الأرقام غير شاملة وقد تتأثر تقديرات النقص. ' if truncated else ''}"
                "عدم الظهور في الكاش لا يثبت الحذف؛ لم نفحص صلاحيات أو نعدل شيئًا.")
        return await interaction.followup.send(text, ephemeral=True,
                                               allowed_mentions=discord.AllowedMentions.none())


    async def _fetch_text(url, headers=None, data=None, req_timeout=12):
        def _go():
            req = urllib.request.Request(url, data=data,
                                         headers={**runtime._HTTP_UA, **(headers or {})})
            with _FETCH_OPENER.open(req, timeout=req_timeout) as r:
                return r.read(runtime._MAX_HTTP_BYTES).decode("utf-8", "ignore")
        return await asyncio.to_thread(_go)


    def parse_platforms(text: str) -> dict:
        """يستخرج روابط المنصات من أي نص → {"youtube": "@x", "twitch": "y", ...}"""
        out = {}
        if not text:
            return out
        m = runtime.re.search(r"youtube\.com/(channel/(UC[\w\-]{15,})|(@[\w.\-]+)|c/([\w.\-]+))", text, runtime.re.I)
        if m:
            out["youtube"] = m.group(2) or m.group(3) or m.group(4)
        else:
            m = runtime.re.search(r"\b(UC[\w\-]{20,})\b", text)
            if m:
                out["youtube"] = m.group(1)
        m = runtime.re.search(r"twitch\.tv/([\w\-]+)", text, runtime.re.I)
        if m and m.group(1).lower() not in ("tv", "videos", "directory", "settings"):
            out["twitch"] = m.group(1).lower()
        m = runtime.re.search(r"kick\.com/([\w\-]+)", text, runtime.re.I)
        if m and m.group(1).lower() not in ("categories", "category", "api", "login"):
            out["kick"] = m.group(1).lower()
        m = runtime.re.search(r"tiktok\.com/@([\w.]+)", text, runtime.re.I)
        if m:
            out["tiktok"] = "@" + m.group(1)
        m = runtime.re.search(r"(?:facebook\.com|fb\.com)/([\w.]+)", text, runtime.re.I)
        if m and m.group(1).lower() not in ("watch", "video", "people", "pages", "gaming", "login"):
            out["facebook"] = m.group(1)
        return out


    def _bare_platform(plat: str, val: str):
        """قيمة باراميتر خام (اسم من غير رابط) → مفتاح موحّد مع تحقق صارم لمنع الحقن."""
        v = (val or "").strip().rstrip("/")
        if not v:
            return None
        if "/" in v or "." in v:
            return runtime.parse_platforms(v).get(plat)
        clean = v.lstrip("@")
        if not runtime._HANDLE_SAFE_RX.match(clean):
            return None
        if plat == "youtube":
            return clean if clean.startswith("UC") else "@" + clean
        if plat == "tiktok":
            return "@" + clean
        if plat in ("twitch", "kick", "facebook"):
            return clean.lower()
        return None


    async def _yt_channel_id(key: str):
        """@handle أو UC-id → channel_id للاستعلام من RSS."""
        if key.startswith("UC") and len(key) > 20:
            return key
        if key in runtime._YT_ID_CACHE:
            return runtime._YT_ID_CACHE[key]
        handle = key if key.startswith("@") else "@" + key
        try:
            html = await runtime._fetch_text(
                f"https://www.youtube.com/{runtime.urllib.parse.quote(handle, safe='@._-')}")
            m = runtime.re.search(r'"channelId":"(UC[\w\-]+)"', html)
            if m:
                runtime_cache.bounded_store(
                    runtime._YT_ID_CACHE, key, m.group(1), max_entries=500)
                return m.group(1)
        except Exception:
            log.exception("Streamer probe failed")
        return None


    def _yt_feed_parse(xml: str) -> list:
        entries = []
        for block in runtime.re.findall(r"<entry>(.*?)</entry>", xml, runtime.re.S):
            vid = runtime.re.search(r"<yt:videoId>([^<]+)</yt:videoId>", block)
            title = runtime.re.search(r"<title>([^<]*)</title>", block)
            entries.append({
                "video_id": vid.group(1) if vid else None,
                "title": (title.group(1) if title else "بث/فيديو جديد")[:200],
            })
        return entries


    def _yt_watch_live(html: str) -> bool:
        return '"isLiveBroadcast":true' in html or '"isLive":true' in html


    async def _youtube_probe(key: str):
        """يوتيوب: RSS (أحدث دخول) + فحص صفحة الواتش = فيديو عادي أو لايف شغّال."""
        cid = await runtime._yt_channel_id(key)
        if not cid:
            return None
        xml = await runtime._fetch_text(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}")
        entries = runtime._yt_feed_parse(xml)
        if not entries:
            return {"live": False}
        top = entries[0]
        probe = {"live": False, "video_id": top["video_id"], "title": top["title"],
                 "url": f"https://www.youtube.com/watch?v={top['video_id']}"}
        if top["video_id"]:
            whtml = await runtime._fetch_text(probe["url"])
            probe["live"] = runtime._yt_watch_live(whtml)
        return probe


    def _twitch_parse(j, login: str):
        """تحليل رد GQL — نقي وقابل للاختبار."""
        user = ((j[0].get("data") or {}).get("user")) if isinstance(j, list) and j else None
        if user is None:
            raise ValueError(f"twitch: {login} مش موجود")
        s = user.get("stream")
        if not s:
            return {"live": False}
        return {"live": True, "title": (s.get("title") or "")[:200],
                "viewers": s.get("viewersCount"),
                "url": f"https://www.twitch.tv/{login}"}


    async def _twitch_probe(login: str):
        """تويتش: GQL بتاع موقعهم العام — باستخدام variables آمنة ضد GraphQL Injection."""
        q = "query($login: String!) { user(login: $login) { login stream { title createdAt viewersCount } } }"
        body = runtime.json.dumps([{"query": q, "variables": {"login": login}}]).encode()
        txt = await runtime._fetch_text(
            "https://gql.twitch.tv/gql", data=body,
            # L16: معرّف العميل قابل للتخصيص عبر TWITCH_GQL_CLIENT_ID — المشغّل لازم يحط ID بتاعه
            headers={"Client-ID": TWITCH_GQL_CLIENT_ID,
                     "Content-Type": "application/json"})
        return runtime._twitch_parse(runtime.json.loads(txt), login)


    def _kick_parse(j, slug: str):
        """تحليل رد Kick API — نقي وقابل للاختبار."""
        ls = j.get("livestream")
        if not ls or not ls.get("is_live"):
            return {"live": False}
        return {"live": True, "title": (ls.get("title") or "")[:200],
                "viewers": ls.get("viewer_count"),
                "url": f"https://kick.com/{slug}"}


    async def _kick_probe(slug: str):
        """كيك: API العام بتاعهم (channels/{slug})."""
        safe = runtime.urllib.parse.quote(slug, safe="_-")
        txt = await runtime._fetch_text(f"https://kick.com/api/v2/channels/{safe}")
        return runtime._kick_parse(runtime.json.loads(txt), slug)


    async def _tiktok_probe(handle: str):
        """تيك توك: فحص الصفحة — لو الحماية مانعتنا نرجع None (مش متأكد)."""
        safe = runtime.urllib.parse.quote(handle, safe="@._-")
        txt = await runtime._fetch_text(f"https://www.tiktok.com/{safe}")
        return runtime._tiktok_scan(txt, handle)


    def _tiktok_scan(txt: str, handle: str):
        """فحص HTML تيك توك — نقي وقابل للاختبار."""
        if len(txt) < 50000 or "captcha" in txt[:8000].lower():
            return None
        if runtime.re.search(r'"isLiveRoom"\s*:\s*(1|true)', txt) or '"isLive":true' in txt:
            return {"live": True, "title": f"بث تيك توك {handle}",
                    "url": f"https://www.tiktok.com/{handle}"}
        return {"live": False}


    async def _fb_probe(page: str):
        """فيسبوك: أفضل مجهود — الجدار الغامق يرجّع None (مش متأكد)."""
        safe = runtime.urllib.parse.quote(page, safe="._-")
        for url in (f"https://m.facebook.com/{safe}",
                    f"https://www.facebook.com/{safe}"):
            try:
                txt = await runtime._fetch_text(url, req_timeout=10)
            except Exception:
                log.exception("Streamer probe failed")
                continue
            low = txt[:4000].lower()
            if "login" in low and "password" in low:
                return None
            if runtime.re.search(r'"is_live"\s*:\s*true|isLiveVideo|live_video_id', txt):
                return {"live": True, "title": f"بث فيسبوك {page}",
                        "url": f"https://www.facebook.com/{page}"}
            if len(txt) > 20000:
                return {"live": False}
        return None


    async def _probe_platform(plat: str, key: str):
        if plat == "youtube":
            return await runtime._youtube_probe(key)
        if plat == "twitch":
            return await runtime._twitch_probe(key)
        if plat == "kick":
            return await runtime._kick_probe(key)
        if plat == "tiktok":
            return await runtime._tiktok_probe(key)
        if plat == "facebook":
            return await runtime._fb_probe(key)
        return None


    def _stream_decide(was_live: bool, last_video_id, probe: dict,
                       platform: str | None = None) -> list:
        """منطق حواف نقي: بث مستقل لكل منصة، وإشعار فيديو جديد ليوتيوب فقط."""
        actions = []
        video_id = probe.get("video_id")
        if probe.get("live"):
            if not was_live:
                actions.append("live_on")
        else:
            if was_live:
                actions.append("live_off")
            if video_id and video_id != last_video_id and platform in (None, "youtube"):
                actions.append("video")
        return actions


    async def _post_live(guild, uid, fr_id, plat, probe) -> bool:
        channel_id = runtime._streamer_channel_id(guild.id, uid, plat, "live")
        channel = guild.get_channel(channel_id) if channel_id else None
        if not isinstance(channel, discord.TextChannel):
            return False
        member = guild.get_member(uid)
        followers_role = guild.get_role(fr_id) if fr_id else None
        thumb = None
        if plat == "youtube" and _yt_video_id_ok(probe.get("video_id")):
            thumb = f"https://i.ytimg.com/vi/{probe['video_id']}/hqdefault.jpg"
        safe_url = runtime._safe_live_url(plat, str(probe.get("url") or ""))
        ok, _ = await runtime._publish_live_alert(
            guild, member, channel, followers_role, plat,
            safe_url=safe_url,
            stream_title=probe.get("title") or "",
            viewers=probe.get("viewers"),
            auto_detected=True,
            extra_thumb=thumb,
        )
        return ok


    async def _post_off(guild, uid, plat, last_video_id):
        channel_id = runtime._streamer_channel_id(guild.id, uid, plat, "live")
        channel = guild.get_channel(channel_id) if channel_id else None
        if not isinstance(channel, discord.TextChannel):
            return False
        member = guild.get_member(uid)
        emoji, name = C.PLATFORM_META.get(plat, ("🔴", "Discord"))
        def _db_read_theme_row_707(db):
            return db.execute(
                "SELECT theme_key FROM streamers WHERE guild_id=? AND user_id=?",
                (guild.id, uid),
            ).fetchone()
        theme_row = await runtime.connection.run_serialized_async(runtime._db, _db_read_theme_row_707)
        theme_key = theme_row[0] if theme_row and theme_row[0] in C.STREAMER_THEMES else "platform"
        theme = C.STREAMER_THEMES[theme_key]
        color = theme["color"] or C.PLATFORM_COLORS.get(plat, 0x95A5A6)
        embed = discord.Embed(
            title=f"{emoji} انتهى البث — {name}",
            color=color,
            timestamp=discord.utils.utcnow(),
        )
        desc = "╰┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈\nلو فاتك — شوف الفيديو هنا 👇"
        # H17/M14: رابط الـ VOD بيمر بحارس الروابط الآمنة ومعرّف الفيديو بيتحقق قبل بناء الرابط
        if last_video_id and plat == "youtube" and _yt_video_id_ok(last_video_id):
            vod_url = runtime._safe_live_url(
                "youtube", f"https://www.youtube.com/watch?v={last_video_id}")
            if vod_url:
                desc += f"\n📼 [مشاهدة آخر بث مسجّل]({vod_url})"
        embed.description = desc
        if member:
            embed.set_author(name=_safe_external_text(member.display_name, limit=32),
                             icon_url=member.display_avatar.url)
        embed.set_footer(text=f"كشف تلقائي • {theme['label']}")
        try:
            await channel.send(
                embed=embed,
                delete_after=600,  # [إصلاح F-18] كشف البث التلقائي مؤقت
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return True
        except Exception:  # noqa: BLE001 - preserve existing behavior
            return False


    async def _post_video(guild, uid, plat, probe) -> bool:
        channel_id = runtime._streamer_channel_id(guild.id, uid, plat, "videos")
        channel = guild.get_channel(channel_id) if channel_id else None
        if not isinstance(channel, discord.TextChannel):
            return False
        member = guild.get_member(uid)
        emoji, name = C.PLATFORM_META.get(plat, ("🎬", "YouTube"))
        def _db_read_theme_row_749(db):
            return db.execute(
                "SELECT theme_key FROM streamers WHERE guild_id=? AND user_id=?",
                (guild.id, uid),
            ).fetchone()
        theme_row = await runtime.connection.run_serialized_async(runtime._db, _db_read_theme_row_749)
        theme_key = theme_row[0] if theme_row and theme_row[0] in C.STREAMER_THEMES else "platform"
        theme = C.STREAMER_THEMES[theme_key]
        color = theme["color"] or C.PLATFORM_COLORS.get(plat, 0xFF0000)
        video_id = probe.get("video_id")
        embed = discord.Embed(
            title=f"{emoji} فيديو جديد — {name}",
            color=color,
            timestamp=discord.utils.utcnow(),
        )
        # H17: عنوان الفيديو جاي من المنصة (RSS) — تهريب + طي الأسطر + قص الطول
        safe_title = _safe_external_text(probe.get("title") or "فيديو جديد", limit=200)
        # M14/H17: رابط الفيديو كمان بيمر بحارس الروابط الآمنة قبل دخول الإيمبد
        safe_url = runtime._safe_live_url(plat, str(probe.get("url") or ""))
        embed.description = (
            f"🎬 **{safe_title or 'فيديو جديد'}**\n"
            + (f"▶️ [شوفه دلوقتي]({safe_url})" if safe_url else "▶️ الرابط غير متاح حاليًا")
        )
        if member:
            embed.set_author(name=_safe_external_text(member.display_name, limit=32),
                             icon_url=member.display_avatar.url)
        if video_id and _yt_video_id_ok(video_id):
            embed.set_thumbnail(url=f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg")
        embed.set_footer(text=f"فيديوهات {name} • {theme['label']}")
        try:
            await channel.send(
                embed=embed,
                delete_after=600,  # [إصلاح F-18] نشر الفيديو الجديد مؤقت
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return True
        except Exception:  # noqa: BLE001 - preserve existing behavior
            return False


    @tasks.loop(seconds=C.STREAM_TICK)
    async def stream_watch_task():
        """يراقب كل حساب على حدة؛ البث المتزامن في منصتين يُنشر في قناتيهما المستقلتين.
        M14: الفحوصات المستحقة تُجمع أولًا وتنفّذ متزامنة بسقف ثابت عشان مهلة 12 ثانية
        لكل فحص ما تعديش دورة الـ 60 ثانية وتكسر جدولة الفحص."""
        try:
            def _db_read_rows_793(db):
                return db.execute(
                    "SELECT guild_id,user_id,platforms,followers_role_id "
                    "FROM streamers WHERE platforms IS NOT NULL AND platforms != '{}'"
                ).fetchall()
            rows = await runtime.connection.run_serialized_async(runtime._db, _db_read_rows_793)
        except Exception as ex:  # noqa: BLE001 - preserve existing behavior
            log.error("stream-watch: تعذر قراءة جدول الصنّاع: %s", ex)
            return
        now = runtime.time.time()
        # ── المرحلة 1: تجميع الفحوصات المستحقة (حالة القاعدة + المواعيد + حد الفشل) ──
        checks = []
        for guild_id, user_id, platforms_json, followers_role_id in rows:
            try:
                platforms = runtime.json.loads(platforms_json or "{}")
            except Exception:
                log.exception("Streamer probe failed")
                continue
            guild = runtime.bot.get_guild(guild_id)
            if guild is None:
                continue
            for platform, key in platforms.items():
                if platform not in C.PLATFORM_META or not key:
                    continue
                try:
                    is_live, auto_live, live_until, last_video_id = runtime._streamer_platform_state(
                        guild_id, user_id, platform,
                    )
                except Exception:  # noqa: BLE001 — خطأ حالة القاعدة ما يوقفش دورة المراقبة كلها
                    log.exception(
                        "stream-watch: تعذّرت قراءة حالة القاعدة لـ %s/%s/%s",
                        guild_id, user_id, platform)
                    continue
                due_key = (guild_id, user_id, platform)
                if auto_live and is_live and live_until and now > live_until:
                    # H20: المهلة انتهت وهو مازال متعلم لايف — ما نصفّرش الحالة فورًا!
                    # التصفير الفوري كان بيخلي الفحص الجاي يعلن نفس البث من الأول.
                    # بنعلّم الصف stale وفضلنا is_live=1: الفحص الطبيعي الجاي هياخد
                    # القرار من المنصة نفسها — لو مازال لايف مفيش إعلان تاني، ولو
                    # اتأكد الأوفلاين مسار live_off العادي بينشر «انتهى البث» ويصفّر
                    # الحالة ويسقط العلم.
                    if _mark_stale_live(due_key):
                        log.info(
                            "stream-watch: مهلة البث انتهت لـ %s/%s/%s — انتظار تأكيد "
                            "الانتهاء من المنصة قبل تصفير الحالة", guild_id, user_id, platform)
                every = C.POLL_EVERY.get(platform, 120)
                if now < runtime.STREAM_DUE.get(due_key, 0):
                    continue
                # STREAM_DUE already enforces the cooldown. Once it expires, probe
                # again rather than extending the deadline forever.
                checks.append((guild, guild_id, user_id, followers_role_id, platform,
                               key, bool(is_live), bool(auto_live), last_video_id, due_key, every))
        if not checks:
            return

        # ── المرحلة 2: فحص المنصات متزامنًا بسقف ثابت (M14) ──
        semaphore = asyncio.Semaphore(STREAM_POLL_CONCURRENCY)

        async def _guarded_probe(plat: str, handle: str):
            async with semaphore:
                return await runtime._probe_platform(plat, handle)

        results = await asyncio.gather(
            *(_guarded_probe(check[4], check[5]) for check in checks),
            return_exceptions=True,
        )

        # ── المرحلة 3: معالجة النتائج بالترتيب مع تسجيل أخطاء كل صانع على حدة ──
        for check, result in zip(checks, results):
            guild, guild_id, user_id, followers_role_id, platform, key, \
                is_live, auto_live, last_video_id, due_key, every = check
            if isinstance(result, BaseException) and not isinstance(result, Exception):
                # إلغاء/إيقاف — ما نبتلعوش ونعيد رفعه
                raise result
            probe = result if not isinstance(result, Exception) else None
            if probe is None:
                # فشل الفحص (خطأ أو جدار حماية) — نفس معاملة الفشل القديمة
                failure = result if isinstance(result, Exception) else ValueError(
                    "مش متأكد — الجدار الحماية مانع")
                fails = runtime.STREAM_FAILS.get(due_key, 0)
                runtime_cache.bounded_store(
                    runtime.STREAM_FAILS, due_key, fails + 1, max_entries=STREAM_CACHE_MAX)
                delay = (C.STREAM_FAIL_COOLDOWN if fails + 1 >= C.STREAM_FAIL_LIMIT
                         else every * 2)
                runtime_cache.bounded_store(
                    runtime.STREAM_DUE, due_key, now + delay, max_entries=STREAM_CACHE_MAX)
                if runtime.STREAM_FAILS[due_key] == C.STREAM_FAIL_LIMIT:
                    log.warning(
                        "stream-watch %s:%s — %s (هدوء %s دقايق)",
                        platform, key, failure, C.STREAM_FAIL_COOLDOWN // 60,
                    )
                continue
            runtime.STREAM_FAILS.pop(due_key, None)
            runtime_cache.bounded_store(
                runtime.STREAM_DUE, due_key, now + every, max_entries=STREAM_CACHE_MAX)
            try:
                actions = runtime._stream_decide(is_live, last_video_id, probe, platform)
            except Exception:  # noqa: BLE001 — قرار تالف ما يوقفش باقي الصنّاع في الدورة
                log.exception(
                    "stream-watch: فشل حساب الإجراءات لـ %s/%s/%s",
                    guild_id, user_id, platform)
                continue
            flight_key = due_key
            if not actions or not runtime_cache.bounded_add(
                    runtime._STREAM_PLATFORM_IN_FLIGHT, flight_key, max_entries=4096):
                continue
            try:
                for action in actions:
                    if action == "live_on":
                        if runtime._streamer_channel_id(guild_id, user_id, platform, "live") is None:
                            log.warning("قناة %s للصانع %s غير مهيأة؛ شغّل /update", platform, user_id)
                            continue
                        ok = await runtime._post_live(
                            guild, user_id, followers_role_id, platform, probe,
                        )
                        if ok:
                            try:
                                def _save_auto_live(db):
                                    db.execute(
                                        "INSERT INTO streamer_platform_state "
                                        "(guild_id,user_id,platform,is_live,auto_live,live_until,last_video_id) "
                                        "VALUES(?,?,?,1,1,?,?) "
                                        "ON CONFLICT(guild_id,user_id,platform) DO UPDATE SET "
                                        "is_live=1,auto_live=1,live_until=excluded.live_until, "
                                        "last_video_id=COALESCE(excluded.last_video_id,streamer_platform_state.last_video_id)",
                                        (guild_id, user_id, platform, now + 12 * 3600,
                                         probe.get("video_id")),
                                    )
                                    runtime._refresh_streamer_live_summary(guild_id, user_id)
                                    db.commit()

                                await runtime.connection.run_serialized_async(runtime._db, _save_auto_live)
                                is_live, auto_live = 1, 1
                                # H20: إعلان جديد ناجح يسقط أي علم stale قديم
                                _STALE_LIVE.pop(due_key, None)
                            except Exception:
                                # الإعلان نُشر فعلًا — منع إعادة الإعلان في الدورة الجاية
                                # بكولداون داخل العملية لحد ما حالة القاعدة تتحفظ.
                                log.exception("Auto live state could not be saved after publish")
                                runtime_cache.bounded_store(
                                    runtime.STREAM_DUE, due_key,
                                    now + C.LIVE_COOLDOWN_SECONDS, max_entries=STREAM_CACHE_MAX)
                    elif action == "live_off":
                        if auto_live:
                            await runtime._post_off(guild, user_id, platform, last_video_id)
                        # manual announcements have no end notice, but stale status is cleared too.

                        def _save_live_off(db):
                            db.execute(
                                "UPDATE streamer_platform_state SET is_live=0,auto_live=0, "
                                "live_until=CASE WHEN auto_live=1 THEN 0 ELSE live_until END "
                                "WHERE guild_id=? AND user_id=? AND platform=?",
                                (guild_id, user_id, platform),
                            )
                            runtime._refresh_streamer_live_summary(guild_id, user_id)
                            db.commit()

                        await runtime.connection.run_serialized_async(runtime._db, _save_live_off)
                        is_live, auto_live = 0, 0
                        # H20: تأكيد الأوفلاين الحقيقي من المنصة = تصفير علم stale
                        _STALE_LIVE.pop(due_key, None)
                    elif action == "video" and platform == "youtube":
                        if runtime._streamer_channel_id(guild_id, user_id, platform, "videos") is None:
                            log.warning("قناة فيديوهات YouTube للصانع %s غير مهيأة؛ شغّل /update", user_id)
                            continue
                        ok = await runtime._post_video(guild, user_id, platform, probe)
                        if ok:
                            def _save_video_id(db):
                                db.execute(
                                    "INSERT INTO streamer_platform_state "
                                    "(guild_id,user_id,platform,last_video_id) VALUES(?,?,?,?) "
                                    "ON CONFLICT(guild_id,user_id,platform) DO UPDATE SET "
                                    "last_video_id=excluded.last_video_id",
                                    (guild_id, user_id, platform, probe.get("video_id")),
                                )
                                runtime._refresh_streamer_live_summary(guild_id, user_id)
                                db.commit()

                            await runtime.connection.run_serialized_async(runtime._db, _save_video_id)
                            last_video_id = probe.get("video_id")
            except Exception as ex:  # noqa: BLE001 - preserve existing behavior
                log.exception("stream-watch: فشل تنفيذ إجراء لـ %s/%s/%s: %s",
                              guild_id, user_id, platform, ex)
            finally:
                runtime._STREAM_PLATFORM_IN_FLIGHT.discard(flight_key)


    @stream_watch_task.before_loop
    async def _before_stream_watch():
        await runtime.bot.wait_until_ready()

    # ── الستريمرز ──
    # إدارة أقسام صنّاع المحتوى فقط عبر Slash؛ أدوات كل صانع محتوى في قناته الخاصة.
    streamer_admin_cmd = app_commands.Group(
        name="streamer-admin",
        description="إدارة أقسام صنّاع المحتوى — للمشرفين فما فوق",
        default_permissions=discord.Permissions(kick_members=True),
        guild_only=True,
    )


    @streamer_admin_cmd.command(name="add", description="إنشاء قسم لصانع محتوى معتمد")
    @app_commands.describe(member="صانع المحتوى")
    @runtime.need_level(3)
    async def streamer_add_cmd(interaction: discord.Interaction, member: discord.Member):
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await runtime.create_streamer_hub(interaction.guild, member.id)
        await interaction.followup.send(result, ephemeral=True)


    @streamer_admin_cmd.command(name="remove", description="إزالة قسم صانع محتوى معتمد")
    @app_commands.describe(member="صانع المحتوى")
    @runtime.need_level(3)
    async def streamer_remove_cmd(interaction: discord.Interaction, member: discord.Member):
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await runtime.remove_streamer_hub(interaction.guild, member.id)
        await interaction.followup.send(result, ephemeral=True)


    @app_commands.command(name="creator", description="🎛️ إدارة حساباتك وقنواتك وقالب البث — لوحة خاصة")
    @app_commands.guild_only()
    async def creator_dashboard_cmd(interaction: discord.Interaction):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        if not runtime._is_registered_streamer(interaction.guild_id, interaction.user.id):
            return await interaction.response.send_message(
                "🔒 اللوحة متاحة لصنّاع المحتوى المعتمدين فقط. قدّم من تذكرة الستريمر أولًا.",
                ephemeral=True,
            )
        embed = runtime._build_streamer_status_embed(
            interaction.guild, interaction.user.id, interaction.user,
        )
        if embed is None:
            return await interaction.response.send_message(
                "⚠️ سجلّك غير جاهز؛ اطلب من الإدارة تشغيل `/update`.", ephemeral=True)
        embed.description = (
            (embed.description or "")
            + "\n\nاستخدم الأزرار لإدارة الحسابات، معاينة البطاقة، تغيير القالب، "
            "أو إعلان بث يدوي. كل ردود الإدارة خاصة بك."
        )
        await interaction.response.send_message(
            embed=embed,
            view=runtime.StreamerLiveButtonView(),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


    @app_commands.command(name="creators", description="📺 قائمة قنوات صنّاع المحتوى حسب المنصة")
    @app_commands.guild_only()
    async def creators_cmd(interaction: discord.Interaction):
        if interaction.guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        streamers = runtime.streamer_hubs.creator_ids(runtime._db, interaction.guild_id)
        if not streamers:
            return await interaction.response.send_message(
                "لا يوجد صنّاع محتوى معتمدون بعد.", ephemeral=True,
            )
        lines = []
        for (user_id,) in streamers:
            channels = runtime.streamer_hubs.creator_channels(runtime._db, interaction.guild_id, user_id, active_only=True)
            lines.append(f"• <@{user_id}>")
            for platform, kind, channel_id in channels:
                platform_name = C.PLATFORM_META.get(platform, ("•", platform))[1]
                kind_name = "فيديوهات" if kind == "videos" else "بث مباشر"
                lines.append(f"  ↳ **{platform_name} / {kind_name}:** <#{channel_id}>")
            if not channels:
                lines.append("  ↳ لا توجد منصة مرتبطة بعد.")
        embed = discord.Embed(
            title="📺 قنوات صنّاع المحتوى حسب المنصة",
            description="\n".join(lines)[:4000],
            color=0x9B59B6,
        )
        embed.set_footer(text="كل قناة تخص صانعًا ومنصة محددين؛ لا توجد قنوات عامة ثابتة للمنصات.")
        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,  # [إصلاح F-17] رد أمر عام كان يبقى للأبد في القناة
            allowed_mentions=discord.AllowedMentions.none(),
        )


    return SimpleNamespace(
        streamer_admin_cmd=streamer_admin_cmd,
        creator_dashboard_cmd=creator_dashboard_cmd,
        creators_cmd=creators_cmd,
        _streamer_channel_id=_streamer_channel_id,
        _streamer_platform_state=_streamer_platform_state,
        _refresh_streamer_live_summary=_refresh_streamer_live_summary,
        _publish_live_alert=_publish_live_alert,
        _StreamerGoLiveSelect=_StreamerGoLiveSelect,
        StreamerGoLiveView=StreamerGoLiveView,
        StreamerLiveModal=StreamerLiveModal,
        streamer_audit_cmd=streamer_audit_cmd,
        _fetch_text=_fetch_text,
        parse_platforms=parse_platforms,
        _bare_platform=_bare_platform,
        _yt_channel_id=_yt_channel_id,
        _yt_feed_parse=_yt_feed_parse,
        _yt_watch_live=_yt_watch_live,
        _youtube_probe=_youtube_probe,
        _twitch_parse=_twitch_parse,
        _twitch_probe=_twitch_probe,
        _kick_parse=_kick_parse,
        _kick_probe=_kick_probe,
        _tiktok_probe=_tiktok_probe,
        _tiktok_scan=_tiktok_scan,
        _fb_probe=_fb_probe,
        _probe_platform=_probe_platform,
        _stream_decide=_stream_decide,
        _post_live=_post_live,
        _post_off=_post_off,
        _post_video=_post_video,
        stream_watch_task=stream_watch_task,
        _before_stream_watch=_before_stream_watch,
    )


class Streamers(commands.Cog):
    """Streamers logic with the existing host services and feature flags."""

    def __init__(self, bindings, safe_view, safe_modal):
        self.components = _make_components(_Runtime(bindings), safe_view, safe_modal)
