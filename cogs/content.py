"""Content subsystem; shared services are injected without opening a DB."""
import asyncio
import logging
import sqlite3
from types import SimpleNamespace

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config as C
import content_game_preferences
import content_outbox
import content_publisher
import epic_offers
import game_room_identity
import guild_content_settings
import member_content_preferences
import safe_source_fetch

log = logging.getLogger(__name__)

# ثوابت محلية بدل تعديل bot.py/config.py (خارج نطاق الإصلاحات):
# المضيف الثابت المطابق لسياسة safe_source_fetch (بدون نطاقات فرعية إطلاقًا).
_GAMERPOWER_FETCH_HOST = "www.gamerpower.com"
# حد قراءة صفحات GamerPower أثناء تحويل روابط المطالبة؛ القراءة نفسها مقطوعة عند الحد.
_GAMERPOWER_MAX_HTML_BYTES = 200_000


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
    @app_commands.command(name="content_settings", description="⚙️ إعداد وجهة المحتوى وتفعيل المصدر للسيرفر")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @app_commands.describe(action="عرض أو تعيين أو تفعيل أو إيقاف المصدر", channel="قناة نصية من نفس السيرفر",
                           source="مصدر المحتوى | Source")
    @app_commands.choices(action=[
        app_commands.Choice(name="📋 عرض الإعداد", value="status"),
        app_commands.Choice(name="💾 حفظ قناة والنشر متوقف", value="set_channel"),
        app_commands.Choice(name="🧹 إزالة الوجهة دون نشر", value="clear_channel"),
        app_commands.Choice(name="▶️ تفعيل المصدر | Enable", value="enable"),
        app_commands.Choice(name="⏸️ إيقاف المصدر | Disable", value="disable"),
    ])
    @app_commands.choices(source=[
        app_commands.Choice(name="🎁 عروض الألعاب | GamerPower", value="gamerpower"),
        app_commands.Choice(name="🎁 ألعاب Epic المجانية | Epic", value="epic-free"),
        app_commands.Choice(name="🎁 Steam 100% | Steam", value="steam-free"),
        app_commands.Choice(name="🎁 GOG 100% | GOG", value="gog-free"),
        app_commands.Choice(name="📰 أخبار CS2 | Steam", value="steamnews-cs2"),
        app_commands.Choice(name="📰 PUBG Battlegrounds | Steam", value="steamnews-pubg-battlegrounds"),
        app_commands.Choice(name="📰 Apex Legends | Steam", value="steamnews-apex-legends"),
        app_commands.Choice(name="📰 Overwatch 2 | Steam", value="steamnews-overwatch-2"),
        app_commands.Choice(name="📰 Call of Duty | Steam", value="steamnews-call-of-duty"),
        app_commands.Choice(name="📰 GTA V Legacy | Steam", value="steamnews-gta-v"),
    ])
    @runtime.need_level(4)
    async def content_settings_cmd(interaction: discord.Interaction, action: str = "status",
                                   channel: discord.TextChannel | None = None, source: str = "epic-free"):
        if interaction.guild is None:
            return await interaction.response.send_message(
                "❌ الأمر للسيرفرات فقط | Server only.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        if action not in ("status", "set_channel", "clear_channel", "enable", "disable") or source not in guild_content_settings._ALLOWED_SOURCES:
            return await interaction.response.send_message(
                "❌ اختيار غير صالح | Invalid action.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        if action == "set_channel" and (
                channel is None or getattr(getattr(channel, "guild", None), "id", None) != interaction.guild.id
                or interaction.guild.get_channel(channel.id) is not channel):
            return await interaction.response.send_message(
                "❌ اختر قناة نصية متاحة من السيرفر | Choose a visible local text channel.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
        if action == "set_channel" and not guild_content_settings.can_send_embeds(interaction.guild, channel):
            return await interaction.response.send_message(
                "❌ البوت محتاج عرض القناة وإرسال الرسائل والإيمبد | Missing channel permissions.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            if action in ("set_channel", "clear_channel"):
                await asyncio.to_thread(guild_content_settings.configure_disabled, C.DB_FILE,
                                        interaction.guild.id, source, channel.id if action == "set_channel" else None)
            channel_id, enabled = await asyncio.to_thread(
                guild_content_settings.read, C.DB_FILE, interaction.guild.id, source)
            if action in ("enable", "disable"):
                target = interaction.guild.get_channel(channel_id) if channel_id else None
                if (channel_id is None or (action == "enable" and (
                        not isinstance(target, discord.TextChannel)
                        or not guild_content_settings.can_send_embeds(interaction.guild, target)))):
                    return await interaction.followup.send(
                        "⚠️ الوجهة غير متاحة أو الصلاحيات ناقصة | Destination unavailable.",
                        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                await asyncio.to_thread(guild_content_settings.set_enabled, C.DB_FILE, interaction.guild.id,
                                        source, channel_id, action == "enable")
                enabled = int(action == "enable")
        except (sqlite3.Error, OSError, ValueError, TypeError):
            log.exception("Content settings unavailable")
            return await interaction.followup.send(
                "❌ تعذّر تأكيد الإعداد؛ قد يكون الحفظ تم. أعد المعاينة | Save outcome may be unknown.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        destination = f"<#{channel_id}>" if channel_id else "غير محددة | Not set"
        # Both the process-level opt-in and a per-source setting are required.
        note = "مفعّل" if enabled else "متوقف"
        # يوصف الرد فعل الإجراء نفسه بدقة بدل عبارة عامة مضللة عن النشر.
        action_note = {
            "status": "عرض الإعداد الحالي دون أي تغيير | Status view only",
            "set_channel": "تم حفظ القناة والنشر متوقف | Channel saved, publishing stays disabled",
            "clear_channel": "تم إزالة الوجهة دون تغيير حالة التفعيل | Destination cleared",
            "enable": "تم تفعيل النشر لهذا المصدر | Publishing enabled for this source",
            "disable": "تم إيقاف النشر لهذا المصدر | Publishing disabled for this source",
        }[action]
        return await interaction.followup.send(
            f"⚙️ المصدر: {source} | القناة: {destination}\n"
            f"{action_note}.\n"
            f"النشر الجديد: {note}؛ المفتاح العام: {'مفعّل' if C.CONTENT_AUTOPUBLISH_ENABLED else 'متوقف'}.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="content_game", description="⚙️ تفضيل لعبة للسيرفر دون تشغيل النشر")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @app_commands.describe(game="معرف ثابت مثل valorant أو cs2", action="عرض أو اختيار أو إلغاء اختيار اللعبة")
    @app_commands.choices(action=[
        app_commands.Choice(name="📋 عرض | Status", value="status"),
        app_commands.Choice(name="✅ اختيار | Select", value="select"),
        app_commands.Choice(name="⏸️ إلغاء | Unselect", value="unselect"),
    ])
    @runtime.need_level(4)
    async def content_game_cmd(interaction: discord.Interaction, game: str, action: str = "status"):
        if action not in ("status", "select", "unselect") or game not in game_room_identity.known_ids():
            return await interaction.response.send_message(
                "❌ استخدم معرف لعبة معروف مثل valorant أو cs2 | Unknown game ID.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            if action != "status":
                await asyncio.to_thread(content_game_preferences.configure, C.DB_FILE,
                                        interaction.guild.id, game, action == "select")
            selected = await asyncio.to_thread(content_game_preferences.read, C.DB_FILE, interaction.guild.id, game)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            log.warning("Content game preferences unavailable")
            return await interaction.followup.send(
                "⚠️ تعذّر تأكيد الإعداد؛ قد يكون الحفظ تم. راجع السجل | Outcome uncertain.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        return await interaction.followup.send(
            f"🎮 `{game}`: {'مختارة' if selected else 'غير مختارة'}.\n"
            "اختيار اللعبة وحده ولا يفعّل النشر | Selection alone does not enable publishing.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="content_games", description="📋 عرض ألعاب المحتوى المختارة للسيرفر")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
    async def content_games_cmd(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            games = await asyncio.to_thread(content_game_preferences.list_selected, C.DB_FILE, interaction.guild.id)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            return await interaction.followup.send(
                "⚠️ تفضيلات الألعاب غير متاحة أو ملتبسة | Preferences unavailable.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        listing = ", ".join(f"`{game}`" for game in games) if games else "لا توجد ألعاب مختارة | None selected"
        return await interaction.followup.send(
            f"🎮 الألعاب المختارة: {listing}\nلا يُفعّل ذلك النشر وحده | Selection alone does not enable publishing.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    _member_game_labels = {
        "cs2": "Counter-Strike 2", "pubg-battlegrounds": "PUBG Battlegrounds",
        "apex-legends": "Apex Legends", "overwatch-2": "Overwatch 2",
        "call-of-duty": "Call of Duty", "gta-v": "GTA V Legacy",
    }
    _member_game_choices = [
        app_commands.Choice(name=_member_game_labels[game], value=game)
        for game in sorted(safe_source_fetch.supported_news_games())
    ]

    @app_commands.command(name="content_interest", description="🔔 اشترك أو ألغِ رسائل أخبار وعروض اللعبة على الخاص")
    @app_commands.guild_only()
    @app_commands.describe(action="عرض أو إدارة اشتراكاتك الخاصة", game="لعبة تدعمها مصادر Steam")
    @app_commands.choices(action=[
        app_commands.Choice(name="📋 عرض اشتراكاتي", value="status"),
        app_commands.Choice(name="🔔 اشتراك لعبة", value="subscribe"),
        app_commands.Choice(name="⏸️ إلغاء لعبة", value="unsubscribe"),
        app_commands.Choice(name="🧹 إلغاء كل الاشتراكات", value="unsubscribe_all"),
    ], game=_member_game_choices)
    async def content_interest_cmd(interaction: discord.Interaction, action: str = "status",
                                   game: str | None = None):
        guild, user = interaction.guild, interaction.user
        if (guild is None or type(getattr(guild, "id", None)) is not int or guild.id <= 0
                or type(getattr(user, "id", None)) is not int or user.id <= 0
                or getattr(user, "bot", True) is not False):
            return await interaction.response.send_message(
                "❌ الأمر متاح للأعضاء داخل السيرفر فقط | Human members in a server only.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if (action not in {"status", "subscribe", "unsubscribe", "unsubscribe_all"}
                or (action in {"subscribe", "unsubscribe"}
                    and game not in safe_source_fetch.supported_news_games())):
            return await interaction.response.send_message(
                "❌ اختر لعبة مدعومة أو إجراءً صحيحًا | Invalid game or action.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            if action == "subscribe":
                inserted = await asyncio.to_thread(
                    member_content_preferences.subscribe, C.DB_FILE, guild.id, user.id, game)
                result = f"✅ {'تم الاشتراك' if inserted else 'أنت مشترك بالفعل'} في `{game}`."
            elif action == "unsubscribe":
                removed = await asyncio.to_thread(
                    member_content_preferences.unsubscribe, C.DB_FILE, guild.id, user.id, game)
                result = f"{'✅ أُلغي الاشتراك' if removed else 'لم يكن هناك اشتراك'} للعبة `{game}`."
            elif action == "unsubscribe_all":
                removed = await asyncio.to_thread(
                    member_content_preferences.unsubscribe_all, C.DB_FILE, guild.id, user.id)
                result = f"✅ أُلغي {removed} اشتراك/اشتراكات خاصة بك."
            else:
                games = await asyncio.to_thread(
                    member_content_preferences.list_games, C.DB_FILE, guild.id, user.id)
                listing = ", ".join(f"`{game_id}`" for game_id in games) or "لا توجد اشتراكات"
                result = f"📋 اشتراكاتك الخاصة: {listing}."
        except (sqlite3.Error, OSError, ValueError, TypeError):
            log.warning("Member content preference unavailable or ambiguous")
            return await interaction.followup.send(
                "⚠️ تعذّر تأكيد الإعداد؛ لم نرسل رسالة خاصة | Preference unavailable; no DM sent.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        state = ("التنبيهات الخاصة متوقفة حاليًا؛ اشتراكك محفوظ ولا تصلك رسائل حتى تفعيلها من الإدارة."
                 if not C.MEMBER_CONTENT_NOTIFICATIONS_ENABLED
                 else "تعمل الرسائل فقط للألعاب التي اشتركت فيها بنفسك.")
        return await interaction.followup.send(
            f"{result}\n{state}\nالمصادر المدعومة: أخبار Steam وعروض Steam المطابقة لمعرّف اللعبة فقط. "
            "للعروض الأخرى لا يوجد ربط موثوق بعد. | Use `/content_interest` to manage opt-in.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="content_preview", description="🔎 فحص مبدئي للعروض بدون نشر أو تخزين")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
    async def content_preview_cmd(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            epic_payload, gamerpower_payload = await asyncio.gather(
                safe_source_fetch.fetch_epic_promotions(), safe_source_fetch.fetch_gamerpower())
            epic_items, epic_skipped = epic_offers.candidates(epic_payload)
            gamerpower_items = await safe_source_fetch.gamerpower_candidates(gamerpower_payload)
        except (safe_source_fetch.SourceFetchError, runtime.aiohttp.ClientError, TimeoutError, OSError, ValueError):
            log.warning("Content preview sources unavailable or rejected")
            return await interaction.followup.send(
                "❌ تعذّر فحص المصادر بأمان؛ لم ننشر شيئًا | Sources unavailable; nothing published.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        return await interaction.followup.send(
            f"🔎 Epic: {len(epic_items)} مرشحًا ({epic_skipped} مستبعد)؛ "
            f"GamerPower: {len(gamerpower_items)} مرشحًا صالح الرابط والانتهاء.\n"
            "هذه مرشحات فقط؛ السعر والإتاحة غير مثبتين مستقلًا، ولا نشر أو تخزين | Preview only.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="news_preview", description="🔎 معاينة أخبار لعبة مدعومة من Steam بدون نشر")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @app_commands.describe(selected_only="محفوظ للتوافق: الفحص دائمًا يتطلب اختيار السيرفر أولاً",
                           game="معرّف لعبة مدعومة مثل cs2 أو apex-legends")
    @runtime.need_level(4)
    async def news_preview_cmd(interaction: discord.Interaction, selected_only: bool = False, game: str = "cs2"):
        if game not in safe_source_fetch.supported_news_games():
            return await interaction.response.send_message(
                "⚠️ اللعبة غير مدعومة للأخبار | Unsupported news game.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        await interaction.response.defer(ephemeral=True, thinking=True)
        # كل المصادر — بما فيها CS2 — تتطلب اختيار السيرفر الصريح قبل أي اتصال بالمصدر.
        try:
            selected = await asyncio.to_thread(content_game_preferences.read, C.DB_FILE, interaction.guild.id, game)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            return await interaction.followup.send(
                "⚠️ تعذّر فحص التفضيل؛ لم نتصل بالمصدر | Preference unavailable; no fetch.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if not selected:
            return await interaction.followup.send(
                "⏸️ اللعبة غير مختارة للسيرفر؛ لم نتصل بالمصدر | Not selected; no fetch.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        try:
            payload = await safe_source_fetch.fetch_steam_news(game)
            candidates, skipped = safe_source_fetch.summarize_steam_news(payload, game_id=game)
        except (safe_source_fetch.SourceFetchError, runtime.aiohttp.ClientError, TimeoutError, OSError, ValueError):
            log.warning("News preview source unavailable or rejected")
            return await interaction.followup.send(
                "❌ تعذّر فحص الأخبار بأمان؛ لم ننشر شيئًا | News unavailable; nothing published.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        return await interaction.followup.send(
            f"📰 أخبار {game} — مرشحات مبدئية: {candidates}، مستبعدة: {skipped}.\n"
            "Steam يجمع مصادر متعددة؛ لم نتحقق من الخبر أو الرابط النهائي. لا نشر أو تخزين | Unverified preview.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    @app_commands.command(name="content_audit", description="🔎 معاينة سجل نشر المحتوى دون إعادة إرسال")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    @runtime.need_level(4)
    async def content_audit_cmd(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            counts, truncated = await asyncio.to_thread(content_outbox.audit, C.DB_FILE, interaction.guild.id)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            log.warning("Content outbox audit unavailable")
            return await interaction.followup.send(
                "⚠️ سجل المحتوى غير متاح أو غير مجهز؛ لم نغيّر شيئًا | Outbox unavailable.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        return await interaction.followup.send(
            "📋 **معاينة سجل المحتوى فقط | Read-only outbox audit**\n"
            f"حجز معلّق: {counts['reserved']}، نتيجة مجهولة: {counts['unknown']}، "
            f"مراجع إرسال مسجلة: {counts['sent']}.\n"
            f"سجلات غير صالحة: {counts['invalid']}، مراجع رسائل مكررة: {counts['shared_message']}.\n"
            f"{'⚠️ العينة مقطوعة؛ الأعداد غير شاملة. ' if truncated else ''}"
            "لا نتحقق من Discord؛ المعلّق والمجهول يحتاجان مراجعة ولا يعنيان إعادة الإرسال.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    def _gamerpower_link(value: object) -> str | None:
        """يقبل رابط HTTPS على مضيف GamerPower الثابت حصرًا (نفس سياسة safe_source_fetch).

        سياسة L28: مضيف واحد مطابق تمامًا (`www.gamerpower.com`) دون أي نطاق فرعي —
        سياسة النطاقات الفرعية القديمة (_GAMERPOWER_HOSTS) لم تعد مستخدمة هنا.
        """
        if not isinstance(value, str) or len(value) > 2048:
            return None
        try:
            parsed = runtime.urllib.parse.urlsplit(value.strip())
            host = (parsed.hostname or "").casefold().rstrip(".")
            if parsed.scheme.casefold() != "https" or parsed.username or parsed.password:
                return None
            if host != _GAMERPOWER_FETCH_HOST:
                return None
            if parsed.port not in (None, 443) or parsed.fragment or "\\" in value:
                return None
            if not parsed.path.startswith("/") or not parsed.path.strip("/"):
                return None
            if parsed.path.rstrip("/").casefold().endswith("/n-a"):
                return None
            return parsed.geturl()
        except (TypeError, ValueError):
            return None


    def _storefront_link(value: object) -> str | None:
        """يقبل HTTPS لمتجر رسمي معروف، ويتحقق من مسار صفحة المنتج للمتاجر ذات الأنماط المعروفة.

        M18: الأنماط مقيّدة بصفحة المنتج نفسها؛ المطابقة تعتمد على المسار فقط —
        أي query/fragment مستبعد من المطابقة لأن urlsplit يفصل المسار عنها.
        التنازل المتبقي الموثّق: المتاجر العامة (amazon/itch/battle.net/...) تقبل أي
        مسار غير فارغ — لا يوجد نمط منتج موثوق يمكن فرضه عليها؛ google play
        غير موجود في قائمة المضيفين (_STORE_HOSTS في bot.py، خارج نطاق الإصلاح).
        """
        if not isinstance(value, str) or len(value) > 2048:
            return None
        try:
            parsed = runtime.urllib.parse.urlsplit(value.strip())
            host = (parsed.hostname or "").casefold().rstrip(".")
            if parsed.scheme.casefold() != "https" or parsed.username or parsed.password:
                return None
            if host not in runtime._STORE_HOSTS or parsed.port not in (None, 443):
                return None
            path = parsed.path or ""
            if not path.strip("/"):
                return None
            if host == "store.steampowered.com" and not runtime.re.match(
                r"^/(?:agecheck/)?app/[0-9]+(?:/|$)", path, flags=runtime.re.IGNORECASE
            ):
                return None
            if host in {"store.epicgames.com", "www.epicgames.com"} and not runtime.re.match(
                r"^/(?:store/)?(?:[a-z]{2}(?:-[a-z]{2})?/)?p/[^/?#]+(?:/|$)",
                path,
                flags=runtime.re.IGNORECASE,
            ):
                return None
            if host in {"gog.com", "www.gog.com"} and not runtime.re.match(
                r"^/(?:[a-z]{2}/)?game/[^/?#]+(?:/|$)", path, flags=runtime.re.IGNORECASE
            ):
                return None
            return parsed.geturl()
        except (TypeError, ValueError):
            return None


    def _storefront_name(url: str) -> str:
        try:
            host = (runtime.urllib.parse.urlsplit(url).hostname or "").casefold().rstrip(".")
        except ValueError:
            return "Official Store"
        return runtime._STORE_HOSTS.get(host, "Official Store")


    def _extract_storefront_link(raw: dict) -> str | None:
        """يستخرج رابط المتجر المباشر من الحقول أو تعليمات العرض، دون قبول رابط وسيط."""
        for key in ("store_url", "direct_url", "game_url", "url", "open_giveaway_url", "open_giveaway"):
            direct = runtime._storefront_link(raw.get(key))
            if direct:
                return direct
        for key in ("instructions", "description"):
            text = str(raw.get(key, ""))
            for candidate in runtime.re.findall(r"https?://[^\s<>\"'`]+", text, flags=runtime.re.IGNORECASE):
                direct = runtime._storefront_link(candidate.rstrip(".,;:!?)]}"))
                if direct:
                    return direct
        return None


    async def _resolve_gamerpower_store_url(session, value: object) -> str | None:
        """يتبع تحويلات GamerPower المحدودة ثم يرجع متجرًا رسميًا فقط؛ لا يتبع نطاقًا وسيطًا مجهولًا."""
        direct = runtime._storefront_link(value)
        if direct:
            return direct
        current = runtime._gamerpower_link(value)
        if current is None:
            return None
        try:
            for _, candidate in runtime.urllib.parse.parse_qsl(runtime.urllib.parse.urlsplit(current).query):
                direct = runtime._storefront_link(candidate)
                if direct:
                    return direct
        except ValueError:
            return None

        for _ in range(5):
            try:
                async with session.get(current, allow_redirects=False) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("Location")
                        if not location:
                            return None
                        next_url = runtime.urllib.parse.urljoin(current, location)
                        direct = runtime._storefront_link(next_url)
                        if direct:
                            return direct
                        next_gamerpower = runtime._gamerpower_link(next_url)
                        if next_gamerpower:
                            current = next_gamerpower
                            continue
                        return None
                    if response.status != 200:
                        return None
                    if (response.headers.get("Content-Encoding", "identity").casefold() != "identity"
                            or response.content_type not in ("text/html", "application/xhtml+xml")):
                        return None
                    # قراءة محدودة الحجم أثناء التحميل نفسه (لا قراءة كاملة ثم قصّ).
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(8192):
                        body.extend(chunk)
                        if len(body) > _GAMERPOWER_MAX_HTML_BYTES:
                            return None
                    page_text = bytes(body).decode("utf-8", errors="replace")
                    candidates = runtime.re.findall(
                        r"""(?:href|url)\s*=\s*["']([^"']+)["']""",
                        page_text,
                        flags=runtime.re.IGNORECASE,
                    )
                    candidates.extend(
                        runtime.re.findall(r"""https?://[^\s<>'"`]+""", page_text, flags=runtime.re.IGNORECASE)
                    )
                    for candidate in candidates:
                        candidate = runtime.urllib.parse.urljoin(current, candidate.strip().rstrip(".,;:!?)]}"))
                        direct = runtime._storefront_link(candidate)
                        if direct:
                            return direct
                    return None
            except Exception as ex:  # noqa: BLE001 - preserve existing behavior
                log.debug("تعذر تحويل رابط GamerPower إلى صفحة متجر رسمية: %s", ex)
                return None
        return None


    def _parse_gamerpower_date(value: object) -> float | None:
        if not isinstance(value, str) or value.strip().casefold() in {"", "n/a", "na", "none"}:
            return None
        try:
            parsed = runtime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=runtime.timezone.utc)
            return parsed.timestamp()
        except (TypeError, ValueError, OverflowError):
            return None


    def _normalize_gamerpower_offer(raw: object) -> dict | None:
        """يتحقق من عرض واحد ويطبّع روابطه وحقوله قبل تمريرها إلى Discord."""
        if not isinstance(raw, dict):
            return None
        try:
            offer_id = str(raw.get("id", "")).strip()
            if not runtime.re.fullmatch(r"[0-9]{1,32}", offer_id):
                return None
            raw_title = raw.get("title")
            if not isinstance(raw_title, str):
                return None
            title = runtime.re.sub(r"\s+", " ", raw_title.strip())
            if not title or str(raw.get("type", "")).strip().casefold() != "game":
                return None
            if str(raw.get("status", "active")).strip().casefold() != "active":
                return None

            source_url = runtime._gamerpower_link(raw.get("gamerpower_url"))
            store_url = runtime._extract_storefront_link(raw)
            if not source_url or not store_url:
                return None

            details_text = " ".join(
                str(raw.get(key, ""))
                for key in ("title", "description", "instructions")
            )
            non_claimable_pattern = (
                r"\bfree[- ]to[- ]play\b|\bfree\s+to\s+play\b|\btrial\b|\bdemo\b|"
                r"\bdownloadable\s+content\b|\bDLC\b|\badd[- ]on\b|"
                r"\bexpansion(?:\s+pack)?\b|"
                r"\bin[- ]game\s+(?:loot|items?|currency|content|cosmetics?|skins?)\b|"
                r"\b(?:free\s+)?(?:loot|cosmetic|skin|currency)\s+(?:drop|pack|bundle|items?)\b|"
                r"\bfree\s+(?:loot|cosmetics?|skins?|items?|currency)\b"
            )
            free_weekend = (
                runtime.re.search(r"\bfree\b", details_text, flags=runtime.re.IGNORECASE)
                and runtime.re.search(r"\bweekend\b", details_text, flags=runtime.re.IGNORECASE)
            )
            if free_weekend or runtime.re.search(
                non_claimable_pattern, details_text, flags=runtime.re.IGNORECASE
            ):
                return None

            end_ts = runtime._parse_gamerpower_date(raw.get("end_date"))
            if end_ts is not None and end_ts <= runtime.time.time():
                return None
            image_url = runtime._gamerpower_link(raw.get("image") or raw.get("thumbnail"))
            description = str(raw.get("description", "")).strip()
            # الروابط القابلة للنقر تقتصر على زرّي المطالبة والمصدر اللذين جرى التحقق منهما.
            description = runtime.re.sub(r"https?://\S+", "", description, flags=runtime.re.IGNORECASE)
            description = description.replace("@everyone", "@ everyone").replace("@here", "@ here")
            description = runtime.re.sub(r"\n{3,}", "\n\n", description)[:1400]
            platforms = runtime.re.sub(r"\s+", " ", str(raw.get("platforms", "")).strip())
            store_name = runtime._storefront_name(store_url)
            if store_name.casefold() not in platforms.casefold():
                platforms = f"{platforms} • {store_name}" if platforms else store_name
            worth = str(raw.get("worth", "")).strip()
            if worth.casefold() in {"", "n/a", "na", "unknown"}:
                worth = ""
            return {
                "id": offer_id,
                "title": title[:256],
                "description": description[:1400],
                "platforms": platforms[:300],
                "store_name": store_name,
                "store_url": store_url,
                "worth": worth[:100],
                "image_url": image_url,
                "source_url": source_url,
                "published_ts": runtime._parse_gamerpower_date(raw.get("published_date")),
                "end_ts": end_ts,
            }
        except (TypeError, ValueError, AttributeError):
            return None


    async def _fetch_free_game_offers() -> list[dict]:
        """يكتشف عروض GamerPower عبر safe_source_fetch المقيّد فقط، ثم يحل روابط المتاجر الرسمية ويرفض غير القابل للتحقق.

        H29: الجلب الأساسي يمرّ حصريًا عبر safe_source_fetch.fetch_gamerpower — مضيف
        مثبّت عبر PublicAddressResolver، بدون اتباع أي تحويلات (redirects)، وقراءة
        JSON محدودة الحجم — فلا يتبقّى أي جلسة خام للاتصال بواجهة GamerPower.
        """
        payload = await safe_source_fetch.fetch_gamerpower()
        if payload is None:
            return []
        if not isinstance(payload, list):
            raise RuntimeError("GamerPower API returned a non-list response")  # noqa: TRY004 - preserve existing behavior

        resolve_candidates = []
        for index, raw in enumerate(payload):
            if (
                isinstance(raw, dict)
                and str(raw.get("type", "")).casefold() == "game"
                and not runtime._extract_storefront_link(raw)
            ):
                resolve_candidates.append((index, raw))
        resolve_candidates.sort(
            key=lambda item: runtime._parse_gamerpower_date(item[1].get("published_date")) or 0,
            reverse=True,
        )
        resolve_limit = 25
        resolve_indices = {index for index, _ in resolve_candidates[:resolve_limit]}
        if len(resolve_candidates) > resolve_limit:
            log.info(
                "[Free Games] resolving direct storefront links for the %d newest of %d offers",
                resolve_limit,
                len(resolve_candidates),
            )

        semaphore = asyncio.Semaphore(5)

        async def _enrich_with_store_url(index, raw, resolver_session):
            if (
                not isinstance(raw, dict)
                or str(raw.get("type", "")).casefold() != "game"
                or runtime._extract_storefront_link(raw)
                or index not in resolve_indices
            ):
                return raw
            open_url = raw.get("open_giveaway_url") or raw.get("open_giveaway")
            async with semaphore:
                store_url = await runtime._resolve_gamerpower_store_url(resolver_session, open_url)
            if store_url:
                enriched = dict(raw)
                enriched["store_url"] = store_url
                return enriched
            return raw

        if not resolve_indices:
            return list(payload)
        headers = {
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Encoding": "identity",
            "User-Agent": "ClanOfBrothers-FreeGames/1.0 (+https://www.gamerpower.com)",
        }
        # جلسة تحويل الروابط مثبّتة على نفس مضيف safe_source_fetch؛ بدون بروكسي أو ضغط،
        # والطلبات تُرسل دائمًا بـallow_redirects=False داخل _resolve_gamerpower_store_url.
        resolver = safe_source_fetch.PublicAddressResolver(host=_GAMERPOWER_FETCH_HOST)
        connector = runtime.aiohttp.TCPConnector(resolver=resolver, use_dns_cache=False, limit=5)
        resolver_timeout = runtime.aiohttp.ClientTimeout(total=12, connect=5, sock_read=8)
        try:
            async with runtime.aiohttp.ClientSession(
                connector=connector, timeout=resolver_timeout, trust_env=False,
                auto_decompress=False, headers=headers,
            ) as resolver_session:
                return await asyncio.gather(
                    *(
                        _enrich_with_store_url(index, raw, resolver_session)
                        for index, raw in enumerate(payload)
                    )
                )
        finally:
            await resolver.close()


    def _free_game_embed(offer: dict) -> discord.Embed:
        """إعلان ثنائي اللغة، صورة كبيرة، معلومات انتهاء مختصرة، وإسناد واضح للمصدر."""
        summary = offer.get("description") or "افتح صفحة المطالبة لمعرفة التفاصيل."
        description = (
            "🎁 **لعبة مجانية لفترة محدودة** — استخدم زر المطالبة بالأسفل.\n"
            "🎁 **Free game for a limited time** — use the Claim button below.\n\n"
            f"{summary}"
        )
        embed = discord.Embed(
            title=f"🎮 {offer['title']}"[:256],
            description=description[:4096],
            color=0x35C98A,
            timestamp=runtime.datetime.fromtimestamp(offer["published_ts"], runtime.timezone.utc)
            if offer.get("published_ts") else discord.utils.utcnow(),
        )
        embed.add_field(
            name="🕹️ المنصات | PLATFORMS",
            value=offer.get("platforms") or "PC",
            inline=True,
        )
        if offer.get("worth"):
            embed.add_field(name="💎 القيمة | VALUE", value=offer["worth"], inline=True)
        if offer.get("end_ts"):
            end_ts = int(offer["end_ts"])
            embed.add_field(
                name="⏳ ينتهي | ENDS",
                value=f"<t:{end_ts}:F> • <t:{end_ts}:R>",
                inline=False,
            )
        if offer.get("image_url"):
            embed.set_image(url=offer["image_url"])
        embed.set_footer(
            text=f"Powered by GamerPower • GP#{offer['id']} • {C.SERVER_NAME_PLAIN}"
        )
        return C.bidi_fix_embed(embed)


    def _free_game_view(offer: dict) -> discord.ui.View:
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(
            label=f"🎁 المطالبة عبر {offer.get('store_name', 'المتجر')} | Claim",
            style=discord.ButtonStyle.link,
            url=offer["store_url"],
        ))
        view.add_item(discord.ui.Button(
            label="🔎 المصدر | GamerPower",
            style=discord.ButtonStyle.link,
            url=offer["source_url"],
        ))
        runtime._format_outgoing_view(view)
        return view


    async def _find_posted_free_game(channel, offer_id: str):
        """استعادة حالة إرسال معلّقة بعد انقطاع بين Discord وحفظ SQLite، دون إعادة الإعلان."""
        own_id = getattr(getattr(runtime.bot, "user", None), "id", None)
        if own_id is None:
            return None
        marker_pattern = runtime.re.compile(rf"(?<![A-Za-z0-9])GP#{runtime.re.escape(offer_id)}(?![0-9])")
        async for message in channel.history(limit=100):
            if getattr(getattr(message, "author", None), "id", None) != own_id:
                continue
            for embed in getattr(message, "embeds", ()):
                footer = getattr(getattr(embed, "footer", None), "text", "") or ""
                if marker_pattern.search(footer):
                    return message
        return None


    async def _process_free_game_offers(guild: discord.Guild, channel, raw_offers: list) -> dict:
        """Legacy publisher; disabled until uncertain sends can be reconciled safely."""
        if not runtime._LEGACY_FREE_GAME_PUBLISH_ENABLED:
            raise RuntimeError("نشر العروض القديم معطّل للمراجعة | Legacy offer publisher disabled")
        if not isinstance(raw_offers, list):
            raise ValueError("قائمة عروض GamerPower ليست قائمة")  # noqa: TRY004 - preserve existing behavior
        offers = []
        seen_ids = set()
        for raw in raw_offers:
            offer = runtime._normalize_gamerpower_offer(raw)
            if offer is not None and offer["id"] not in seen_ids:
                offers.append(offer)
                seen_ids.add(offer["id"])
        offers.sort(key=lambda item: item.get("published_ts") or 0, reverse=True)
        result = {
            "baseline": 0,
            "posted": 0,
            "recovered": 0,
            "skipped": max(0, len(raw_offers) - len(offers)),
            "errors": [],
        }
        if raw_offers and not offers:
            # لا نثبت baseline على رد لا يحتوي أي رابط متجر رسمي؛ يمكن إعادة فحصه لاحقًا.
            return result

        def _db_read_initialized_744(db):
            return db.execute(
                "SELECT 1 FROM free_game_sync_state WHERE guild_id=?", (guild.id,)
            ).fetchone()
        initialized = await runtime.connection.run_serialized_async(runtime._db, _db_read_initialized_744)
        max_posts = max(1, int(C.FREE_GAMES_MAX_POSTS_PER_PASS))
        if initialized is None:
            # أظهر حتى 3 من أحدث العروض الحالية عند أول تشغيل؛ سجّل الباقي بصمت حتى لا يُغرق الروم.
            now = runtime.time.time()
            initial_live = {offer["id"] for offer in offers[:max_posts]}

            def _seed_baseline(db):
                db.execute(
                    "INSERT OR IGNORE INTO free_game_sync_state(guild_id, initial_scan_at) VALUES(?,?)",
                    (guild.id, now),
                )
                db.executemany(
                    "INSERT OR IGNORE INTO free_game_posts(guild_id, offer_id, state, first_seen_at) "
                    "VALUES(?, ?, ?, ?)",
                    ((guild.id, offer["id"], "pending" if offer["id"] in initial_live else "baseline", now)
                     for offer in offers),
                )
                db.commit()

            # تسجيل baseline كدفعة واحدة خارج حلقة الأحداث
            await runtime.connection.run_serialized_async(runtime._db, _seed_baseline)
            result["baseline"] = max(0, len(offers) - len(initial_live))
        for offer in offers:
            def _db_read_row_770(db):
                return db.execute(
                    "SELECT state FROM free_game_posts WHERE guild_id=? AND offer_id=?",
                    (guild.id, offer["id"]),
                ).fetchone()
            row = await runtime.connection.run_serialized_async(runtime._db, _db_read_row_770)
            if row is None:
                now = runtime.time.time()

                def _register_offer(db, _gid=guild.id, _oid=offer["id"], _now=now):
                    db.execute(
                        "INSERT OR IGNORE INTO free_game_posts(guild_id, offer_id, state, first_seen_at) "
                        "VALUES(?, ?, 'pending', ?)",
                        (_gid, _oid, _now),
                    )
                    db.commit()

                await runtime.connection.run_serialized_async(runtime._db, _register_offer)
                state = "pending"
            else:
                state = row[0]
            if state in {"baseline", "posted"}:
                continue
            if state != "pending":
                result["errors"].append(f"حالة غير معروفة للعرض {offer['id']}: {state}")
                continue

            # L18: فحص حد الدفعة قبل أي قراءة لسجل القناة — العرض المتجاوز للحد
            # لا يستحق مسح 100 رسالة تاريخية؛ يُعاد تقييمه في الدورة التالية.
            if result["posted"] >= max_posts:
                continue
            try:
                existing = await runtime._find_posted_free_game(channel, offer["id"])
            except Exception as ex:  # noqa: BLE001 - preserve existing behavior
                result["errors"].append(f"تعذر فحص التكرار للعرض {offer['id']}: {ex}")
                continue
            if existing is not None:
                def _mark_recovered(db, _mid=existing.id, _gid=guild.id, _oid=offer["id"]):
                    db.execute(
                        "UPDATE free_game_posts SET state='posted', message_id=?, posted_at=? "
                        "WHERE guild_id=? AND offer_id=?",
                        (_mid, runtime.time.time(), _gid, _oid),
                    )
                    db.commit()

                await runtime.connection.run_serialized_async(runtime._db, _mark_recovered)
                result["recovered"] += 1
                continue

            try:
                message = await channel.send(
                    embed=runtime._free_game_embed(offer),
                    view=runtime._free_game_view(offer),
                    allowed_mentions=discord.AllowedMentions.none(),
                )

                def _mark_posted(db, _mid=message.id, _gid=guild.id, _oid=offer["id"]):
                    db.execute(
                        "UPDATE free_game_posts SET state='posted', message_id=?, posted_at=? "
                        "WHERE guild_id=? AND offer_id=?",
                        (_mid, runtime.time.time(), _gid, _oid),
                    )
                    db.commit()

                await runtime.connection.run_serialized_async(runtime._db, _mark_posted)
                result["posted"] += 1
            except Exception as ex:  # noqa: BLE001 - preserve existing behavior
                # يبقى السجل pending، وتتم المحاولة مجددًا في الدورة التالية؛ لا نسجّل نجاحًا وهميًا.
                result["errors"].append(f"تعذر نشر العرض {offer['id']} ({offer['title']}): {ex}")
        return result


    @tasks.loop(seconds=C.FREE_GAMES_POLL_INTERVAL)
    async def free_games_task():
        if not runtime._LEGACY_FREE_GAME_PUBLISH_ENABLED:
            return
        try:
            offers = await runtime._fetch_free_game_offers()
        except Exception as ex:  # noqa: BLE001 - preserve existing behavior
            log.warning("[Free Games] تعذر جلب عروض GamerPower؛ سيُعاد الفحص لاحقًا: %s", ex)
            return
        for guild in list(runtime.bot.guilds):
            channel = runtime.find_text_channel(guild, C.GAM_FREE_GAMES)
            if channel is None:
                continue
            try:
                result = await runtime._process_free_game_offers(guild, channel, offers)
                if result["baseline"]:
                    log.info("[Free Games] established initial baseline for guild %s (%d active games)",
                             guild.id, result["baseline"])
                if result["posted"] or result["recovered"]:
                    log.info("[Free Games] guild %s: posted=%d recovered=%d",
                             guild.id, result["posted"], result["recovered"])
                if result["skipped"]:
                    log.warning("[Free Games] guild %s: ignored %d unverified/malformed offers",
                                guild.id, result["skipped"])
                for err in result["errors"]:
                    log.warning("[Free Games] guild %s: %s", guild.id, err)
            except Exception:
                log.exception("[Free Games] failed while processing guild %s", guild.id)


    @free_games_task.before_loop
    async def _wait_free_games_task():
        await runtime.bot.wait_until_ready()
        await asyncio.sleep(10)

    @tasks.loop(minutes=30)
    async def guarded_content_task():
        if not C.CONTENT_AUTOPUBLISH_ENABLED:
            return
        bot_id = getattr(runtime.bot.user, "id", None)
        for guild in list(runtime.bot.guilds):
            try:
                await content_publisher.publish_guild(
                    C.DB_FILE, guild, bot_id, enabled=lambda: C.CONTENT_AUTOPUBLISH_ENABLED)
            except Exception:
                log.exception("Guarded content pass failed; unresolved operations require review")

    @guarded_content_task.before_loop
    async def _wait_guarded_content_task():
        await runtime.bot.wait_until_ready()

    member_notification_cursor = None
    _MEMBER_NOTIFY_CONCURRENCY = 5  # L29: سقف التزامن بين السيرفرات داخل الدورة الواحدة.

    @tasks.loop(minutes=30)
    async def member_content_notifications_task():
        nonlocal member_notification_cursor
        if not C.MEMBER_CONTENT_NOTIFICATIONS_ENABLED:
            return
        bot_id = getattr(runtime.bot.user, "id", None)
        guilds = list(runtime.bot.guilds)
        if member_notification_cursor is not None:
            guild_ids = [getattr(guild, "id", None) for guild in guilds]
            if member_notification_cursor in guild_ids:
                start = (guild_ids.index(member_notification_cursor) + 1) % len(guilds)
                guilds = guilds[start:] + guilds[:start]
        # L29: تُوزّع ميزانية الدورة العامة على السيرفرات بالترتيب قبل الإطلاق المتزامن،
        # حتى يبقى الحد الإجمالي (MAX_MEMBER_DMS_GLOBAL_PER_PASS) محترمًا رغم التزامن.
        remaining = content_publisher.MAX_MEMBER_DMS_GLOBAL_PER_PASS
        planned = []
        for guild in guilds[:content_publisher.MAX_MEMBER_GUILDS_PER_PASS]:
            budget = min(content_publisher.MAX_MEMBER_DMS_PER_GUILD_PASS, remaining)
            if budget <= 0:
                break
            remaining -= budget
            planned.append((guild, budget))
        if not planned:
            return
        member_notification_cursor = getattr(planned[-1][0], "id", member_notification_cursor)
        semaphore = asyncio.Semaphore(_MEMBER_NOTIFY_CONCURRENCY)

        async def _notify_guild(guild, budget):
            if not C.MEMBER_CONTENT_NOTIFICATIONS_ENABLED:
                return 0
            try:
                async with semaphore:
                    result = await content_publisher.notify_guild_members(
                        C.DB_FILE, guild, bot_id, enabled=lambda: C.MEMBER_CONTENT_NOTIFICATIONS_ENABLED,
                        max_notifications=budget)
            except Exception:
                log.exception("Member content notification pass failed for guild %s; uncertain DMs are not retried",
                              getattr(guild, "id", None))
                return 0
            return result["sent"]

        results = await asyncio.gather(*(_notify_guild(guild, budget) for guild, budget in planned),
                                       return_exceptions=True)
        sent_total = sum(count for count in results if isinstance(count, int))
        if sent_total:
            log.info("Member content notifications sent across guilds: %d", sent_total)

    @member_content_notifications_task.before_loop
    async def _wait_member_content_notifications_task():
        await runtime.bot.wait_until_ready()

    return SimpleNamespace(
        guarded_content_task=guarded_content_task,
        member_content_notifications_task=member_content_notifications_task,
        content_settings_cmd=content_settings_cmd,
        content_interest_cmd=content_interest_cmd,
        content_game_cmd=content_game_cmd,
        content_games_cmd=content_games_cmd,
        content_preview_cmd=content_preview_cmd,
        news_preview_cmd=news_preview_cmd,
        content_audit_cmd=content_audit_cmd,
        _gamerpower_link=_gamerpower_link,
        _storefront_link=_storefront_link,
        _storefront_name=_storefront_name,
        _extract_storefront_link=_extract_storefront_link,
        _resolve_gamerpower_store_url=_resolve_gamerpower_store_url,
        _parse_gamerpower_date=_parse_gamerpower_date,
        _normalize_gamerpower_offer=_normalize_gamerpower_offer,
        _fetch_free_game_offers=_fetch_free_game_offers,
        _free_game_embed=_free_game_embed,
        _free_game_view=_free_game_view,
        _find_posted_free_game=_find_posted_free_game,
        _process_free_game_offers=_process_free_game_offers,
        free_games_task=free_games_task,
        _wait_free_games_task=_wait_free_games_task,
    )


class Content(commands.Cog):
    """Content logic with the existing host services and feature flags."""

    def __init__(self, bindings, safe_view, safe_modal):
        self.components = _make_components(_Runtime(bindings), safe_view, safe_modal)

    async def cog_load(self):
        if C.CONTENT_AUTOPUBLISH_ENABLED:
            self.components.guarded_content_task.start()
        if C.MEMBER_CONTENT_NOTIFICATIONS_ENABLED:
            self.components.member_content_notifications_task.start()

    async def cog_unload(self):
        self.components.guarded_content_task.cancel()
        self.components.member_content_notifications_task.cancel()

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        if getattr(member, "bot", True) is True:
            return
        try:
            await asyncio.to_thread(
                member_content_preferences.remove_member, C.DB_FILE,
                member.guild.id, member.id)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            log.warning("Member content preferences could not be cleaned after departure")
