"""ROB RUN catalog, documented on-demand API access, and reviewed updates.

Collections search uses an offline user-provided snapshot; documented API JSON
is fetched only on request and cached by rob_run_api. The separate normalized
feed checker remains inert by default and never scrapes HTML or publishes during sync.
"""
import asyncio
import logging
import time
from urllib.parse import urlsplit

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config as C
import rob_run_api
import rob_run_catalog
import rob_run_state
import rob_run_sync


log = logging.getLogger(__name__)

METAFORGE_HOME = "https://metaforge.app/rob-run"
METAFORGE_COLLECTIONS = f"{METAFORGE_HOME}/collections"
METAFORGE_DATABASE = f"{METAFORGE_HOME}/database"
METAFORGE_DATABASE_ALL = f"{METAFORGE_HOME}/database/all/page/1"
METAFORGE_MAPS = f"{METAFORGE_HOME}/map"
METAFORGE_LOOTY_BAY = f"{METAFORGE_MAPS}/looty-bay"
METAFORGE_SALES_CENTER = f"{METAFORGE_MAPS}/sales-center"
METAFORGE_LENNYS_MOTEL = f"{METAFORGE_MAPS}/lennys-motel"
METAFORGE_PRISON = f"{METAFORGE_MAPS}/prison"
METAFORGE_SETTLEMENTS = f"{METAFORGE_MAPS}/settlements"
METAFORGE_HEISTS = f"{METAFORGE_HOME}/heists"
METAFORGE_SHIPMENTS = f"{METAFORGE_HOME}/shipments"
METAFORGE_LOOT = f"{METAFORGE_HOME}/loot"
METAFORGE_WORKBENCHES = f"{METAFORGE_HOME}/workbenches"
METAFORGE_CARGO = f"{METAFORGE_HOME}/cargo"
METAFORGE_WEAPONS = f"{METAFORGE_HOME}/weapons/compare"
METAFORGE_JAIL_TIME = f"{METAFORGE_HOME}/jail-time"
METAFORGE_ROULETTE = f"{METAFORGE_HOME}/roulette"
METAFORGE_TERMS = "https://metaforge.app/terms"

_SECTION_CHANNELS = {
    "collections": C.ROB_RUN_COLLECTIONS,
    "database": C.ROB_RUN_DATABASE,
    "maps": C.ROB_RUN_MAPS,
}
_SECTION_PANELS = {
    "collections": "rob_run_collections",
    "database": "rob_run_database",
    "maps": "rob_run_maps",
}
_UPDATES_PANEL = "rob_run_updates"
_SOURCE_FIELD = "Verified source snapshot | ROB RUN"
_UPDATE_FIELD = "Latest reviewed change | ROB RUN"
_PANEL_MARKER_PREFIX = "CB-PANEL:v1:"


class RobRunDeliveryError(RuntimeError):
    """A tracked card cannot be safely edited in place."""


def _validate_source_urls() -> None:
    for value in globals().values():
        if not isinstance(value, str) or not value.startswith("https://metaforge.app/"):
            continue
        parts = urlsplit(value)
        if (parts.scheme != "https" or parts.hostname != "metaforge.app"
                or parts.username is not None or parts.password is not None
                or parts.port not in (None, 443) or parts.fragment):
            raise RuntimeError("Invalid fixed MetaForge source URL")


_validate_source_urls()


class RobRunLinksView(discord.ui.View):
    """Small, consistent link-button set; no image assets are copied or hotlinked."""

    def __init__(self, *, section: str = "home"):
        super().__init__(timeout=None)
        links = {
            "home": (("📦 المجموعات", METAFORGE_COLLECTIONS),
                     ("🔎 قاعدة العناصر", METAFORGE_DATABASE),
                     ("🗺️ الخرائط", METAFORGE_MAPS),
                     ("📰 أدلة اللعبة", METAFORGE_HOME)),
            "collections": (("فتح المجموعات | Open Collections", METAFORGE_COLLECTIONS),),
            "database": (("فتح قاعدة العناصر | Open Database", METAFORGE_DATABASE),
                         ("وثائق API | API Access", rob_run_api.API_DOCS_URL)),
            "maps": (("فتح الخرائط | Open Maps", METAFORGE_MAPS),),
            "updates": (("MetaForge ROB RUN", METAFORGE_HOME),
                        ("شروط الموقع | Site Terms", METAFORGE_TERMS)),
        }
        for label, url in links.get(section, links["home"]):
            self.add_item(discord.ui.Button(label=label, style=discord.ButtonStyle.link, url=url))


def _embed(title: str, description: str, color: int = 0xE08B45) -> discord.Embed:
    result = discord.Embed(title=title, description=description, color=color)
    result.set_footer(text="MetaForge مصدر مجتمعي؛ قد تتغيّر بيانات اللعبة مع التحديثات.")
    return C.bidi_fix_embed(result)


def start_embed() -> discord.Embed:
    embed = _embed(
        "🚔 ROB RUN | مركز المعلومات",
        "مرحبًا بك في دليل ROB RUN. استخدم الأزرار أو أوامر `/rob` لفتح المجموعات، "
        "قاعدة العناصر، الخرائط، وأدوات التخطيط.\n\n"
        "⚠️ المعلومات والقيم من مصدر مجتمعي وقد تتغيّر؛ افتح المصدر وتحقّق داخل اللعبة "
        "قبل اتخاذ قرار يعتمد على السعر أو موقع الغنيمة.",
        0x1E3A5F,
    )
    embed.add_field(
        name="طريقة الاستخدام | How to use",
        value=("• المجموعات: المتطلبات، قيمة الصندوق، والمكسب المعروض.\n"
               "• API: `/rob api` لعرض JSON الموثّق عند الطلب مع رابط المصدر.\n"
               "• قاعدة العناصر: التصنيفات، الأوصاف، وروابط صفحات العناصر.\n"
               "• الخرائط: افتح الخريطة التفاعلية من المصدر.\n"
               "• التحديثات: راجع الكاش وحالة المزامنة المنفصلة."),
        inline=False,
    )
    return C.bidi_fix_embed(embed)


def collections_embed() -> discord.Embed:
    embed = _embed(
        "📦 مجموعات ROB RUN | Collections",
        (f"فهرس محلي قابل للبحث: **{len(rob_run_catalog.COLLECTIONS)} من "
         f"{rob_run_catalog.EXPECTED_COLLECTION_COUNT} مجموعة** في النص المستخرج. "
         "استخدم `/rob collections` للتصفّح أو اكتب كلمة من اسم مجموعة/عنصر للبحث.\n\n"
         f"**غير مدخلة بعد:** {', '.join(rob_run_catalog.MISSING_COLLECTIONS)}.\n"
         "البيانات لقطة ثابتة غير متصلة بالمصدر الحي، بلا تاريخ التقاط موثّق؛ "
         "قيم الصناديق وأسعار العناصر قد تتغيّر مع تحديثات اللعبة. تحقّق من المصدر أو داخل اللعبة."),
        0xD97736,
    )
    embed.add_field(
        name="بحث داخل Discord | Search in Discord",
        value=("`/rob collections` — تصفّح كل المجموعات.\n"
               "`/rob collections search:medications` — ابحث باسم أي عنصر أو مجموعة."),
        inline=False,
    )
    embed.add_field(
        name="المصدر | Source",
        value=f"[صفحة Collections في MetaForge]({rob_run_catalog.SOURCE_URL})",
        inline=False,
    )
    return C.bidi_fix_embed(embed)


def _money(value: int) -> str:
    return f"${value:,}"


def collections_catalog_embed(results, *, page: int, query: str | None) -> discord.Embed:
    page_count = max(1, (len(results) + RobRunCollectionsView.PAGE_SIZE - 1)
                     // RobRunCollectionsView.PAGE_SIZE)
    start = page * RobRunCollectionsView.PAGE_SIZE
    current = results[start:start + RobRunCollectionsView.PAGE_SIZE]
    title = "📦 نتائج مجموعات ROB RUN | Collections"
    description = (
        f"**النتائج:** {len(results)} · الصفحة {page + 1}/{page_count}"
        + (f" · البحث: `{discord.utils.escape_markdown(query)[:80]}`" if query else "")
        + f"\n**اكتمال الفهرس:** {len(rob_run_catalog.COLLECTIONS)}/"
        f"{rob_run_catalog.EXPECTED_COLLECTION_COUNT}; غير مدخل: "
        f"{', '.join(rob_run_catalog.MISSING_COLLECTIONS)}."
        + "\nاختر مجموعة من القائمة لعرض كل العناصر المطلوبة والقيم المسجّلة. "
        "الأرقام لقطة غير حيّة وقد تتغير مع تحديثات اللعبة."
    )
    embed = _embed(title, description, 0xD97736)
    for index, collection in enumerate(current, start=start + 1):
        items = "\n".join(
            f"{item.quantity:,}× {discord.utils.escape_markdown(item.name)}"
            if item.quantity > 1 else discord.utils.escape_markdown(item.name)
            for item in collection.items
        )
        value = (
            f"**العناصر المطلوبة:**\n{items}\n"
            f"**بيع منفرد:** {_money(collection.items_sell_for)} · "
            f"**{discord.utils.escape_markdown(collection.crate_name)}:** {_money(collection.crate_value)} · "
            f"**الفرق:** +{_money(collection.gain)}"
        )
        embed.add_field(
            name=f"{index}. {discord.utils.escape_markdown(collection.title)}",
            value=value, inline=False,
        )
    return C.bidi_fix_embed(embed)


def collection_detail_embed(collection: rob_run_catalog.Collection) -> discord.Embed:
    embed = _embed(
        f"📦 {discord.utils.escape_markdown(collection.title)}",
        (f"المتطلبات والقيم كما وردت في لقطة غير حيّة ضمن فهرس جزئي "
         f"({len(rob_run_catalog.COLLECTIONS)}/{rob_run_catalog.EXPECTED_COLLECTION_COUNT}). "
         f"غير مدخل: {', '.join(rob_run_catalog.MISSING_COLLECTIONS)}. "
         "لا يوجد تاريخ التقاط موثّق؛ تحقّق من الأسعار داخل اللعبة قبل البيع أو التخطيط."),
        0xD97736,
    )
    items = "\n".join(
        f"**{item.quantity:,}×** {discord.utils.escape_markdown(item.name)}"
        if item.quantity > 1 else discord.utils.escape_markdown(item.name)
        for item in collection.items
    )
    embed.add_field(name="العناصر المطلوبة | Required items", value=items, inline=False)
    embed.add_field(name="بيع العناصر منفردة", value=_money(collection.items_sell_for), inline=True)
    embed.add_field(
        name=discord.utils.escape_markdown(collection.crate_name),
        value=_money(collection.crate_value), inline=True,
    )
    embed.add_field(name="الفرق المعروض | Gain", value=f"+{_money(collection.gain)}", inline=True)
    embed.add_field(
        name="المصدر",
        value=f"[صفحة Collections في MetaForge]({rob_run_catalog.SOURCE_URL})",
        inline=False,
    )
    return C.bidi_fix_embed(embed)


def _rob_run_api_error_text(code: str) -> str:
    if code == "server_history_requires_region_and_id":
        return "سجل الخادم يحتاج قيمتي region وserver_id من نتيجة `/rob api endpoint:servers`."
    if code == "invalid_server_history_identifier":
        return "منطقة الخادم أو معرّفه غير صالح. استخدم القيم كما يعرضها MetaForge."
    if code == "server_history_identifiers_not_applicable":
        return "حقلا region وserver_id مخصصان فقط لمسار سجل الخادم."
    if code in {"local_api_rate_limit", "api_retry_after_active", "api_rate_limited"}:
        return "تم بلوغ حد الطلبات أو أرسل MetaForge مهلة انتظار؛ استخدم الكاش أو حاول لاحقًا."
    if code == "api_response_too_large":
        return "استجابة API تجاوزت الحد الآمن المحلي؛ افتح صفحة MetaForge مباشرةً."
    if code in {"api_unexpected_response_type", "api_invalid_json", "api_payload_not_renderable"}:
        return "تغيّر شكل استجابة API أو لم تعد JSON صالحة؛ لم تُعرض بيانات غير مفهومة."
    if code in {"unsafe_api_dns", "unexpected_api_destination"}:
        return "تعذّر التحقق من وجهة MetaForge الآمنة؛ لم تُرسل البيانات إلى وجهة أخرى."
    if code == "api_http_error":
        return "أعاد MetaForge حالة HTTP غير ناجحة؛ لم تُعرض استجابة الخطأ."
    return "تعذّر جلب بيانات MetaForge الآن؛ لا توجد نسخة حديثة صالحة للعرض."


def _api_age_label(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3_600:
        return f"{seconds // 60}m"
    return f"{seconds // 3_600}h {(seconds % 3_600) // 60}m"


def rob_run_api_embed(endpoint: str, pages, page: int, result: rob_run_api.ApiResult) -> discord.Embed:
    """Raw bounded JSON page with visible MetaForge attribution and cache freshness."""
    page_count = max(1, len(pages))
    description = (
        f"JSON كما ورد من المصدر · الصفحة {page + 1}/{page_count}"
        "\nالشكل الخام مقصود؛ الوثائق لا تحدد أسماء الحقول."
    )
    if result.stale:
        description = "⚠️ تعذر التحديث؛ هذه نسخة مخزنة وقديمة.\n" + description
    description += f"\n```json\n{pages[page]}\n```"
    embed = discord.Embed(
        title=f"MetaForge API · {rob_run_api.endpoint_label(endpoint)}",
        description=description,
        color=0x315E83,
    )
    embed.add_field(
        name="Source / Attribution",
        value=(f"[MetaForge ROB RUN]({rob_run_api.ATTRIBUTION_URL}) · "
               f"[API docs]({rob_run_api.API_DOCS_URL})"),
        inline=False,
    )
    embed.add_field(
        name="Fetched",
        value=f"<t:{int(result.fetched_at)}:R> · cache age {_api_age_label(result.age_seconds)}",
        inline=False,
    )
    embed.set_footer(text="MetaForge community data · on-demand · cached")
    return embed


class RobRunApiView(discord.ui.View):
    """Private pagination for a bounded raw API response; includes attribution on each page."""

    def __init__(self, owner_id: int, endpoint: str, pages, result: rob_run_api.ApiResult):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.endpoint = endpoint
        self.pages = tuple(pages)
        self.result = result
        self.page = 0
        self._render()

    def _render(self):
        self.clear_items()
        previous = discord.ui.Button(
            label="السابق | Previous", style=discord.ButtonStyle.secondary,
            disabled=self.page <= 0,
        )
        previous.callback = self._previous_page
        self.add_item(previous)
        next_page = discord.ui.Button(
            label="التالي | Next", style=discord.ButtonStyle.secondary,
            disabled=self.page + 1 >= len(self.pages),
        )
        next_page.callback = self._next_page
        self.add_item(next_page)
        self.add_item(discord.ui.Button(
            label="MetaForge", style=discord.ButtonStyle.link,
            url=rob_run_api.ATTRIBUTION_URL,
        ))

    async def _change_page(self, interaction: discord.Interaction, page: int):
        if interaction.user.id != self.owner_id:
            return await interaction.response.send_message(
                "هذه المعاينة خاصة بالشخص الذي طلب البيانات.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        self.page = min(max(0, page), max(0, len(self.pages) - 1))
        self._render()
        await interaction.response.edit_message(
            embed=rob_run_api_embed(self.endpoint, self.pages, self.page, self.result),
            view=self,
        )

    async def _previous_page(self, interaction: discord.Interaction):
        await self._change_page(interaction, self.page - 1)

    async def _next_page(self, interaction: discord.Interaction):
        await self._change_page(interaction, self.page + 1)


def database_embed() -> discord.Embed:
    embed = _embed(
        "🔎 قاعدة عناصر ROB RUN | Item Database",
        "بيانات العناصر المنشورة متاحة عند الطلب عبر `/rob api endpoint:items`، ويمكن البحث داخل استجابة JSON. "
        "تظل صفحة المصدر أدناه مرجعًا بصريًا، ولا تُعرض الصور تلقائيًا قبل تثبيت مخطط موثّق لها.",
        0x3B6B82,
    )
    embed.add_field(
        name="قاعدة العناصر | Database",
        value=(f"[كل العناصر]({METAFORGE_DATABASE_ALL}) · "
               f"[التصنيفات]({METAFORGE_DATABASE})"),
        inline=False,
    )
    return C.bidi_fix_embed(embed)


def maps_embed() -> discord.Embed:
    embed = _embed(
        "🗺️ الخرائط والأدلة | Maps & Guides",
        "روابط الخرائط تفتح المصدر التفاعلي مباشرةً؛ تفاصيل الطبقات ومواقع الـLoot "
        "قد تتغيّر، لذا راجع تاريخ التحديث داخل الصفحة.",
        0x39755F,
    )
    for label, url in (
        ("Looty Bay", METAFORGE_LOOTY_BAY),
        ("Sales Center", METAFORGE_SALES_CENTER),
        ("Lenny's Motel", METAFORGE_LENNYS_MOTEL),
        ("Prison", METAFORGE_PRISON),
        ("Settlements", METAFORGE_SETTLEMENTS),
    ):
        embed.add_field(name=label, value=f"[فتح الخريطة | Open map]({url})", inline=True)
    embed.add_field(
        name="أدوات اللعبة | Game tools",
        value=(f"[Heists]({METAFORGE_HEISTS}) · [Shipments]({METAFORGE_SHIPMENTS}) · "
               f"[Loot spots]({METAFORGE_LOOT}) · [Workbenches]({METAFORGE_WORKBENCHES})\n"
               f"[Cargo]({METAFORGE_CARGO}) · [Weapons]({METAFORGE_WEAPONS}) · "
               f"[Jail-time calculator]({METAFORGE_JAIL_TIME}) · [Roulette]({METAFORGE_ROULETTE})"),
        inline=False,
    )
    return C.bidi_fix_embed(embed)


def updates_embed() -> discord.Embed:
    embed = _embed(
        "🔄 تحديثات ROB RUN | Update status",
        "✅ وثائق MetaForge تسمح باستخدام Free للبوتات والمشاريع المجتمعية، بلا مفتاح API، مع إظهار رابط MetaForge. "
        "`/rob api` يطلب أحد مسارات ROB RUN الموثّقة فقط عند استخدام العضو، ويخزّن النتائج مؤقتًا "
        "(5 دقائق للحالة الحية و12 ساعة لبيانات اللعبة). الحد الداخلي **15 طلبًا/دقيقة**، أقل من سقف Free البالغ 20.\n\n"
        "استجابة JSON تُعرض كما وصلت لأن الوثائق لا تحدد مخطط الحقول؛ البحث نصي ولا يفترض أسماء حقول أو صور. "
        "المزامنة الخلفية والمراجعات القديمة تظل متوقفة؛ لا يوجد polling دوري أو كتابة إلى قاعدة البيانات. "
        "فشل الطلب يمكن أن يعرض كاشًا قديمًا بوسم واضح، وإلا يظهر تنبيه دون تخمين.",
        0x7B5A33,
    )
    embed.add_field(
        name="المصدر والسياسة | Source & policy",
        value=(f"[ROB RUN | Data source]({rob_run_api.ATTRIBUTION_URL}) · "
               f"[API Access]({rob_run_api.API_DOCS_URL}) · "
               f"[شروط الاستخدام]({METAFORGE_TERMS})"),
        inline=False,
    )
    return C.bidi_fix_embed(embed)


def _schema_ready_for_panel(guild_id):
    ready, reason = rob_run_state.schema_status(C.DB_FILE)
    if ready:
        return True
    if reason in ("required_manual_migration_missing", "database_unavailable"):
        return False
    raise RobRunDeliveryError("ROB RUN schema mismatch; preserving the existing tracked card")


def _section_panel_embed(section, factory, guild_id):
    embed = factory()
    if guild_id is None or not _schema_ready_for_panel(guild_id):
        return embed
    snapshot = rob_run_state.get_snapshot(C.DB_FILE, guild_id, section)
    if snapshot is None or snapshot["approved_by"] is None:
        return embed
    value = _source_field_value(
        snapshot["title"], snapshot["content_text"], snapshot["source_url"],
        snapshot["checked_at"],
    )
    return _replace_panel_field(embed, _SOURCE_FIELD, value)


def _updates_panel_embed(guild_id):
    embed = updates_embed()
    if guild_id is None or not _schema_ready_for_panel(guild_id):
        return embed
    history = rob_run_state.recent_history(C.DB_FILE, guild_id, limit=1)
    if not history:
        return embed
    latest = history[0]
    value = _change_field_value(latest, latest["reviewer_id"], latest["changed_at"])
    return _replace_panel_field(embed, _UPDATE_FIELD, value)


def panel_specs(guild_id=None):
    """Tracked guide panels; when available, render only the approved saved snapshot."""
    return (
        (C.ROB_RUN_START, "rob_run_start", start_embed, lambda: RobRunLinksView(section="home")),
        (C.ROB_RUN_COLLECTIONS, "rob_run_collections",
         lambda: _section_panel_embed("collections", collections_embed, guild_id),
         lambda: RobRunLinksView(section="collections")),
        (C.ROB_RUN_DATABASE, "rob_run_database",
         lambda: _section_panel_embed("database", database_embed, guild_id),
         lambda: RobRunLinksView(section="database")),
        (C.ROB_RUN_MAPS, "rob_run_maps",
         lambda: _section_panel_embed("maps", maps_embed, guild_id),
         lambda: RobRunLinksView(section="maps")),
        (C.ROB_RUN_UPDATES, "rob_run_updates",
         lambda: _updates_panel_embed(guild_id), lambda: RobRunLinksView(section="updates")),
    )


def _safe_untrusted_text(value, limit):
    if not isinstance(value, str):
        value = str(value)
    escaped = discord.utils.escape_mentions(discord.utils.escape_markdown(value))
    return escaped[:limit]


def _relative_time(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return "unknown"
    return f"<t:{int(value)}:R>"


def _panel_has_marker(message, key):
    found = []
    for embed in getattr(message, "embeds", ()) or ():
        footer = getattr(embed, "footer", None)
        text = C._BIDI_CLEAN_RX.sub("", str(getattr(footer, "text", "") or ""))
        found.extend(line for line in text.splitlines() if line.startswith(_PANEL_MARKER_PREFIX))
    return found == [_PANEL_MARKER_PREFIX + key]


def _replace_panel_field(base_embed, field_name, field_value):
    embed = discord.Embed.from_dict(base_embed.to_dict())
    matches = [index for index, field in enumerate(embed.fields) if field.name == field_name]
    if len(matches) > 1:
        raise RobRunDeliveryError("Tracked card contains ambiguous duplicate data fields")
    if matches:
        embed.set_field_at(matches[0], name=field_name, value=field_value, inline=False)
    else:
        if len(embed.fields) >= 25:
            raise RobRunDeliveryError("Tracked card has no free field for verified source data")
        embed.add_field(name=field_name, value=field_value, inline=False)
    return embed


def _remove_panel_field(base_embed, field_name):
    embed = discord.Embed.from_dict(base_embed.to_dict())
    matches = [index for index, field in enumerate(embed.fields) if field.name == field_name]
    if len(matches) > 1:
        raise RobRunDeliveryError("Tracked card contains ambiguous duplicate data fields")
    if matches:
        embed.remove_field(matches[0])
    return embed


def _safe_source_link(value, allowed_host=None):
    allowed_host = allowed_host or C.ROB_RUN_SOURCE_LINK_HOST or C.ROB_RUN_SOURCE_HOST
    try:
        return rob_run_sync.validate_source_url(value, allowed_host)
    except rob_run_sync.RobRunSourceError:
        return None


def _source_field_value(title, content, source_url, checked_at, *, allowed_host=None):
    safe_title = _safe_untrusted_text(title, 120)
    safe_content = _safe_untrusted_text(content, 10_000)
    safe_link = _safe_source_link(source_url, allowed_host)
    link_label = (f"[Open verified source]({safe_link})" if safe_link
                  else "Verified source link hidden; review allowlist configuration")
    suffix = f"\n\n{link_label} · checked {_relative_time(checked_at)}"
    prefix = f"**{safe_title}**\n"
    budget = 1024 - len(prefix) - len(suffix)
    if budget < 32:
        raise RobRunDeliveryError("Source metadata is too long for a safe Discord card")
    if len(safe_content) > budget:
        marker = "… (open source for the rest)"
        safe_content = safe_content[:max(0, budget - len(marker))].rstrip() + marker
    return prefix + safe_content + suffix


def _change_field_value(review, reviewer_id, when, *, allowed_host=None):
    source_url = _safe_source_link(review["source_url"], allowed_host)
    link_label = f"[Source]({source_url})" if source_url else "Source link unavailable"
    suffix = (f"\n\n{link_label} · reviewed <t:{int(when)}:R> "
              f"by reviewer `{reviewer_id}`")
    budget = 1024 - len(suffix)
    if budget < 32:
        raise RobRunDeliveryError("Source link is too long for the change card")
    full_summary = _safe_untrusted_text(review["diff_summary"], 3_000)
    summary = full_summary[:budget]
    if len(full_summary) > budget:
        summary = summary[:max(0, budget - 1)] + "…"
    return summary + suffix


class RobRunReviewView(discord.ui.View):
    """Ephemeral reviewer decisions; no response or source candidate is broadcast publicly."""

    def __init__(self, cog, guild_id, review_id, *, delivery_state="ready"):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.review_id = review_id
        self.delivery_state = delivery_state
        self.used = False
        if delivery_state in ("in_progress", "unknown"):
            self.approve.label = "Retry tracked-card edits"
            self.reject.label = "Restore approved data & reject"

    async def _authorize(self, interaction):
        return self.cog._is_reviewer(interaction, expected_guild_id=self.guild_id)

    @discord.ui.button(label="Approve & update tracked cards", style=discord.ButtonStyle.success)
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._authorize(interaction):
            return await interaction.response.send_message(
                "❌ يلزم مراجع موثوق بمستوى الإدارة المناسب. | Authorized reviewer required.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if self.used:
            return await interaction.response.send_message(
                "⚠️ أُرسل القرار من هذه المعاينة بالفعل؛ افتح `/rob review` من جديد.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        self.used = True
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self.cog._approve_review(
                interaction.guild, self.review_id, interaction.user.id,
                retry_unknown=self.delivery_state in ("unknown", "in_progress"),
            )
        except Exception:
            log.exception("ROB RUN review approval failed; the source snapshot was not committed")
            return await interaction.followup.send(
                "⚠️ لم يُعتمد التغيير في السجل. قد تكون إحدى البطاقات عُدّلت جزئيًا؛ "
                "أعد فتح `/rob review` واتبع خيار الاستعادة أو إعادة المحاولة.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        self.stop()
        return await interaction.followup.send(
            "✅ اعتُمدت البيانات بعد مراجعتها، وعُدّلت البطاقات المسجّلة في مكانها دون إنشاء رسائل جديدة.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label="Reject candidate", style=discord.ButtonStyle.danger)
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._authorize(interaction):
            return await interaction.response.send_message(
                "❌ يلزم مراجع موثوق بمستوى الإدارة المناسب. | Authorized reviewer required.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if self.used:
            return await interaction.response.send_message(
                "⚠️ أُرسل القرار من هذه المعاينة بالفعل؛ افتح `/rob review` من جديد.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        self.used = True
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self.cog._reject_review(
                interaction.guild, self.review_id, interaction.user.id,
                retry_unknown=self.delivery_state in ("unknown", "in_progress"),
            )
        except Exception:
            log.exception("ROB RUN review rejection/restore failed")
            return await interaction.followup.send(
                "⚠️ لم يُحسم القرار؛ راجع البطاقات المسجّلة ثم أعد فتح `/rob review`.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        self.stop()
        return await interaction.followup.send(
            "✅ رُفض المرشّح؛ بقيت البيانات المعتمدة كما هي، واستُعيدت البطاقة إن كانت نتيجة تعديلها ملتبسة.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def _authorize_collection_view(interaction, owner_id):
    if interaction.user.id == owner_id:
        return True
    await interaction.response.send_message(
        "هذه القائمة خاصة بالشخص الذي فتحها. | This private catalog belongs to its requester.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
    )
    return False


class RobRunCollectionsView(discord.ui.View):
    """Private collection browser with bounded pages and requester-bound controls."""

    PAGE_SIZE = 8

    def __init__(self, owner_id: int, results, *, query: str | None = None, page: int = 0):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.results = tuple(results)
        self.query = query
        page_count = max(1, (len(self.results) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self.page = min(max(0, page), page_count - 1)
        self._render()

    def _render(self):
        self.clear_items()
        start = self.page * self.PAGE_SIZE
        current = self.results[start:start + self.PAGE_SIZE]
        options = [
            discord.SelectOption(
                label=record.title[:100], value=record.key,
                description=f"Gain +{_money(record.gain)} · crate {_money(record.crate_value)}"[:100],
            )
            for record in current
        ]
        if options:
            select = discord.ui.Select(
                placeholder="اختر مجموعة لعرض العناصر والقيم | Select a collection",
                options=options, min_values=1, max_values=1,
            )
            select.callback = self._choose_collection
            self.add_item(select)
            self.collection_select = select

        previous = discord.ui.Button(
            label="السابق | Previous", style=discord.ButtonStyle.secondary,
            disabled=self.page <= 0,
        )
        previous.callback = self._previous_page
        self.add_item(previous)

        next_page = discord.ui.Button(
            label="التالي | Next", style=discord.ButtonStyle.secondary,
            disabled=start + self.PAGE_SIZE >= len(self.results),
        )
        next_page.callback = self._next_page
        self.add_item(next_page)
        self.add_item(discord.ui.Button(
            label="مصدر البيانات | MetaForge", style=discord.ButtonStyle.link,
            url=rob_run_catalog.SOURCE_URL,
        ))

    async def _choose_collection(self, interaction: discord.Interaction):
        if not await _authorize_collection_view(interaction, self.owner_id):
            return
        selected_key = self.collection_select.values[0]
        collection = next((row for row in self.results if row.key == selected_key), None)
        if collection is None:
            return await interaction.response.send_message(
                "تعذّر العثور على المجموعة المختارة؛ افتح `/rob collections` من جديد.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )
        detail_view = RobRunCollectionDetailView(
            self.owner_id, self.results, collection.key, query=self.query, page=self.page)
        await interaction.response.edit_message(
            embed=collection_detail_embed(collection), view=detail_view,
        )

    async def _change_page(self, interaction: discord.Interaction, page: int):
        if not await _authorize_collection_view(interaction, self.owner_id):
            return
        page_count = max(1, (len(self.results) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self.page = min(max(0, page), page_count - 1)
        self._render()
        await interaction.response.edit_message(
            embed=collections_catalog_embed(self.results, page=self.page, query=self.query), view=self,
        )

    async def _previous_page(self, interaction: discord.Interaction):
        await self._change_page(interaction, self.page - 1)

    async def _next_page(self, interaction: discord.Interaction):
        await self._change_page(interaction, self.page + 1)


class RobRunCollectionDetailView(discord.ui.View):
    """Return path for one collection detail; no public broadcast or image hotlink."""

    def __init__(self, owner_id: int, results, selected_key: str, *, query=None, page=0):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.results = tuple(results)
        self.selected_key = selected_key
        self.query = query
        self.page = page
        back = discord.ui.Button(label="رجوع للنتائج | Back", style=discord.ButtonStyle.secondary)
        back.callback = self._back_to_results
        self.add_item(back)
        self.add_item(discord.ui.Button(
            label="صفحة المصدر | MetaForge", style=discord.ButtonStyle.link,
            url=rob_run_catalog.SOURCE_URL,
        ))

    async def _back_to_results(self, interaction: discord.Interaction):
        if not await _authorize_collection_view(interaction, self.owner_id):
            return
        view = RobRunCollectionsView(
            self.owner_id, self.results, query=self.query, page=self.page)
        await interaction.response.edit_message(
            embed=collections_catalog_embed(self.results, page=self.page, query=self.query),
            view=view,
        )


class RobRun(commands.Cog):
    """On-demand API browsing plus links and a separate gated normalized-feed sync."""

    rob = app_commands.Group(name="rob", description="🚔 مصادر ومراجعات ROB RUN")

    def __init__(self, *, bot_instance=None, get_cfg=None, staff_level=None, api_client=None):
        self._client = bot_instance
        self._get_cfg = get_cfg
        self._staff_level = staff_level or (lambda _member: 0)
        self._api_client = api_client or rob_run_api.MetaForgeRobRunApi()

    async def cog_load(self):
        source, status = rob_run_sync.source_configuration_status()
        if source is None:
            if status not in ("paused_disabled", "paused_permission_gate"):
                log.warning("ROB RUN sync remains paused: %s", status)
            return
        ready, reason = await asyncio.to_thread(rob_run_state.schema_status, C.DB_FILE)
        if not ready:
            log.warning("ROB RUN sync remains paused; manual schema readiness is %s", reason)
            return
        if not self._primary_guild_id():
            log.warning("ROB RUN sync remains paused; no primary guild is configured")
            return
        if not self.sync_task.is_running():
            self.sync_task.start()

    async def cog_unload(self):
        self.sync_task.cancel()

    @staticmethod
    def _primary_guild_id():
        value = getattr(C, "PRIMARY_GUILD_ID", None) or getattr(C, "GUILD_ID", None)
        return value if type(value) is int and value > 0 else None

    def _is_reviewer(self, interaction, *, expected_guild_id=None):
        guild = getattr(interaction, "guild", None)
        member = getattr(interaction, "user", None)
        if (guild is None or not isinstance(member, discord.Member)
                or guild.id != getattr(member.guild, "id", None)
                or (expected_guild_id is not None and guild.id != expected_guild_id)):
            return False
        try:
            return self._staff_level(member) >= 4
        except (TypeError, ValueError, AttributeError):
            return False

    async def _sync_once(self):
        source, _status = rob_run_sync.source_configuration_status()
        guild_id = self._primary_guild_id()
        if source is None or guild_id is None or self._client is None:
            return
        guild = self._client.get_guild(guild_id)
        if guild is None:
            return
        ready, _reason = await asyncio.to_thread(rob_run_state.schema_status, C.DB_FILE)
        if not ready:
            return
        attempted_at = time.time()
        try:
            await asyncio.to_thread(
                rob_run_state.begin_attempt, C.DB_FILE, guild_id, source.fingerprint, now=attempted_at)
            feed = await rob_run_sync.fetch_feed(source)
            result = await asyncio.to_thread(
                rob_run_state.apply_feed, C.DB_FILE, guild_id, source.fingerprint, feed["sections"],
                now=time.time(), feed_hash=feed["feed_hash"], generated_at=feed["generated_at"],
                etag=feed["etag"], last_modified=feed["last_modified"],
                retention_seconds=C.ROB_RUN_HISTORY_RETENTION_SECONDS,
                history_per_section=C.ROB_RUN_HISTORY_PER_SECTION,
                review_due_seconds=C.ROB_RUN_REVIEW_DUE_SECONDS,
            )
        except rob_run_sync.RobRunSourceError as exc:
            await self._record_sync_failure(guild_id, source, exc.code)
            return
        except Exception:
            await self._record_sync_failure(guild_id, source, "sync_internal_error")
            log.exception("ROB RUN sync failed; last-known-good data was retained")
            return
        log.info(
            "ROB RUN source check completed for guild %s: baseline=%d unchanged=%d staged=%d "
            "pending=%d advanced=%d previously_rejected=%d",
            guild_id, len(result["baseline"]), len(result["unchanged"]), len(result["staged"]),
            len(result["pending"]), len(result["source_advanced"]), len(result["rejected"]),
        )

    async def _record_sync_failure(self, guild_id, source, error_code):
        try:
            await asyncio.to_thread(
                rob_run_state.mark_failure, C.DB_FILE, guild_id, source.fingerprint,
                now=time.time(), error_code=error_code,
            )
        except Exception:
            log.warning("ROB RUN failed to persist a bounded sync status; snapshots were not changed")
        log.warning("ROB RUN source check failed (%s); the last approved snapshot was kept", error_code)

    @tasks.loop(seconds=C.ROB_RUN_SYNC_INTERVAL_SECONDS)
    async def sync_task(self):
        await self._sync_once()

    @sync_task.before_loop
    async def _before_sync_task(self):
        if self._client is not None:
            await self._client.wait_until_ready()

    async def _tracked_panel(self, guild, panel_key, channel_name):
        if not callable(self._get_cfg):
            raise RobRunDeliveryError("Panel registry is unavailable")
        try:
            cfg = await asyncio.to_thread(self._get_cfg, guild.id)
        except Exception as exc:
            raise RobRunDeliveryError("Could not read the panel registry") from exc
        if not isinstance(cfg, dict) or not isinstance(cfg.get("panels"), dict):
            raise RobRunDeliveryError("Panel registry is malformed")
        entry = cfg["panels"].get(panel_key)
        if not isinstance(entry, dict):
            raise RobRunDeliveryError("The expected bot panel is not tracked")
        channel_id, message_id = entry.get("ch"), entry.get("msg")
        if type(channel_id) is not int or channel_id <= 0 or type(message_id) is not int or message_id <= 0:
            raise RobRunDeliveryError("The tracked panel reference is invalid")
        matches = [channel for channel in guild.text_channels if channel.name == channel_name]
        if len(matches) != 1 or matches[0].id != channel_id:
            raise RobRunDeliveryError("The panel channel is missing or ambiguous")
        channel = matches[0]
        me = getattr(guild, "me", None)
        if me is None:
            raise RobRunDeliveryError("Bot member permissions are unavailable")
        permissions = channel.permissions_for(me)
        if not all((permissions.view_channel, permissions.read_message_history,
                    permissions.send_messages, permissions.embed_links)):
            raise RobRunDeliveryError("Required permissions for the tracked panel are missing")
        try:
            message = await channel.fetch_message(message_id)
        except discord.DiscordException as exc:
            raise RobRunDeliveryError("The tracked panel could not be fetched") from exc
        bot_id = getattr(getattr(self._client, "user", None), "id", None)
        if (bot_id is None or getattr(getattr(message, "author", None), "id", None) != bot_id
                or len(getattr(message, "embeds", ()) or ()) != 1
                or not _panel_has_marker(message, panel_key)):
            raise RobRunDeliveryError("The tracked message is not an unambiguous bot-owned ROB RUN card")
        return channel, message

    @staticmethod
    async def _edit_tracked_message(message, embed):
        updated = await message.edit(
            embed=embed, allowed_mentions=discord.AllowedMentions.none())
        if (updated is None or getattr(updated, "id", None) != getattr(message, "id", None)
                or getattr(getattr(updated, "author", None), "id", None)
                != getattr(getattr(message, "author", None), "id", None)):
            raise RobRunDeliveryError("Discord did not confirm the expected tracked-message edit")
        return updated

    async def _approve_review(self, guild, review_id, reviewer_id, *, retry_unknown=False):
        source, source_status = rob_run_sync.source_configuration_status()
        if source is None:
            raise RobRunDeliveryError(f"Source approval gate is closed ({source_status})")
        ready, reason = await asyncio.to_thread(rob_run_state.schema_status, C.DB_FILE)
        if not ready:
            raise RobRunDeliveryError(f"Manual schema is unavailable ({reason})")
        review = await asyncio.to_thread(rob_run_state.get_review, C.DB_FILE, guild.id, review_id)
        if review is None or review["state"] != "pending":
            raise RobRunDeliveryError("Review is no longer pending")
        section = review["section"]
        if _safe_source_link(review["source_url"], source.link_host) is None:
            raise RobRunDeliveryError("Candidate source link no longer matches the approved host allowlist")
        initial_baseline = review["base_hash"] == review["candidate_hash"]
        _section_channel, section_message = await self._tracked_panel(
            guild, _SECTION_PANELS[section], _SECTION_CHANNELS[section])
        updates_message = None
        if not initial_baseline:
            _updates_channel, updates_message = await self._tracked_panel(
                guild, _UPDATES_PANEL, C.ROB_RUN_UPDATES)
            if section_message.id == updates_message.id:
                raise RobRunDeliveryError("Two panel keys point to the same Discord message")

        now = time.time()
        delivery = await asyncio.to_thread(
            rob_run_state.begin_delivery, C.DB_FILE, guild.id, review_id,
            reviewer_id=reviewer_id, now=now,
            max_source_age=min(C.ROB_RUN_SYNC_INTERVAL_SECONDS + 300, C.ROB_RUN_MAX_STALE_SECONDS),
            retry_unknown=retry_unknown, decision="approve",
        )
        try:
            section_embed = _replace_panel_field(
                section_message.embeds[0], _SOURCE_FIELD,
                _source_field_value(delivery["title"], delivery["candidate_text"],
                                    delivery["source_url"], now, allowed_host=source.link_host),
            )
            await self._edit_tracked_message(section_message, section_embed)
            if not initial_baseline:
                updates_embed_copy = _replace_panel_field(
                    updates_message.embeds[0], _UPDATE_FIELD,
                    _change_field_value(delivery, reviewer_id, now, allowed_host=source.link_host),
                )
                await self._edit_tracked_message(updates_message, updates_embed_copy)
            await asyncio.to_thread(
                rob_run_state.approve_review, C.DB_FILE, guild.id, review_id,
                reviewer_id=reviewer_id, now=time.time(),
                retention_seconds=C.ROB_RUN_HISTORY_RETENTION_SECONDS,
                history_per_section=C.ROB_RUN_HISTORY_PER_SECTION,
            )
        except Exception:
            await self._mark_delivery_unknown(guild.id, review_id, "discord_edit_or_commit_uncertain")
            raise

    async def _reject_review(self, guild, review_id, reviewer_id, *, retry_unknown=False):
        review = await asyncio.to_thread(rob_run_state.get_review, C.DB_FILE, guild.id, review_id)
        if review is None or review["state"] != "pending":
            raise RobRunDeliveryError("Review is no longer pending")
        if review["delivery_state"] == "ready":
            await asyncio.to_thread(
                rob_run_state.reject_review, C.DB_FILE, guild.id, review_id,
                reviewer_id=reviewer_id, now=time.time(),
                retention_seconds=C.ROB_RUN_HISTORY_RETENTION_SECONDS,
                history_per_section=C.ROB_RUN_HISTORY_PER_SECTION,
            )
            return

        # An earlier edit may have changed one card before its receipt was saved.
        # Restore the prior approved data (or static local card for an unreviewed baseline).
        snapshot = await asyncio.to_thread(
            rob_run_state.get_snapshot, C.DB_FILE, guild.id, review["section"])
        if snapshot is None or snapshot["content_hash"] != review["base_hash"]:
            raise RobRunDeliveryError("The approved snapshot changed; manual review is required")
        initial_baseline = review["base_hash"] == review["candidate_hash"]
        _section_channel, section_message = await self._tracked_panel(
            guild, _SECTION_PANELS[review["section"]], _SECTION_CHANNELS[review["section"]])
        updates_message = None
        if not initial_baseline:
            _updates_channel, updates_message = await self._tracked_panel(
                guild, _UPDATES_PANEL, C.ROB_RUN_UPDATES)
            if section_message.id == updates_message.id:
                raise RobRunDeliveryError("Two panel keys point to the same Discord message")
        delivery = await asyncio.to_thread(
            rob_run_state.begin_delivery, C.DB_FILE, guild.id, review_id,
            reviewer_id=reviewer_id, now=time.time(), max_source_age=C.ROB_RUN_MAX_STALE_SECONDS,
            retry_unknown=retry_unknown, decision="reject",
        )
        del delivery
        try:
            if snapshot["approved_by"] is None:
                section_embed = _remove_panel_field(section_message.embeds[0], _SOURCE_FIELD)
            else:
                section_embed = _replace_panel_field(
                    section_message.embeds[0], _SOURCE_FIELD,
                    _source_field_value(snapshot["title"], snapshot["content_text"],
                                        snapshot["source_url"], snapshot["checked_at"]),
                )
            await self._edit_tracked_message(section_message, section_embed)
            if not initial_baseline:
                history = await asyncio.to_thread(
                    rob_run_state.recent_history, C.DB_FILE, guild.id, limit=1)
                if history:
                    latest = history[0]
                    updates_embed_copy = _replace_panel_field(
                        updates_message.embeds[0], _UPDATE_FIELD,
                        _change_field_value(latest, latest["reviewer_id"], latest["changed_at"]),
                    )
                else:
                    updates_embed_copy = _remove_panel_field(updates_message.embeds[0], _UPDATE_FIELD)
                await self._edit_tracked_message(updates_message, updates_embed_copy)
            await asyncio.to_thread(
                rob_run_state.reject_review, C.DB_FILE, guild.id, review_id,
                reviewer_id=reviewer_id, now=time.time(), restored=True,
                retention_seconds=C.ROB_RUN_HISTORY_RETENTION_SECONDS,
                history_per_section=C.ROB_RUN_HISTORY_PER_SECTION,
            )
        except Exception:
            await self._mark_delivery_unknown(guild.id, review_id, "restore_edit_uncertain")
            raise

    async def _mark_delivery_unknown(self, guild_id, review_id, error_code):
        try:
            await asyncio.to_thread(
                rob_run_state.mark_delivery_unknown, C.DB_FILE, guild_id, review_id,
                now=time.time(), error_code=error_code,
            )
        except Exception:
            log.warning("ROB RUN review delivery remains unresolved; manual inspection is required")

    async def _status_embed(self, guild_id):
        embed = updates_embed()
        source, source_status = rob_run_sync.source_configuration_status()
        ready, schema_reason = await asyncio.to_thread(rob_run_state.schema_status, C.DB_FILE)
        if source is None:
            detail = {
                "paused_disabled": "⏸️ المصدر متوقف: يلزم تفعيل المزامنة صراحةً بعد مراجعة النطاق.",
                "paused_permission_gate": "⏸️ المصدر متوقف: بوابة تأكيد الإذن غير مفعّلة.",
            }.get(source_status, "⏸️ إعداد رابط/مضيف المصدر غير مكتمل؛ لم يُجرَ أي اتصال.")
            embed.description = detail
            return C.bidi_fix_embed(embed)
        if not ready:
            embed.description = (
                "⏸️ المصدر مُهيّأ لكن المزامنة متوقفة لأن ترحيل قاعدة البيانات اليدوي غير جاهز "
                f"(`{schema_reason}`). لم يُجرَ أي تعديل تلقائي للمخطط."
            )
            return C.bidi_fix_embed(embed)
        state = await asyncio.to_thread(rob_run_state.get_sync_state, C.DB_FILE, guild_id)
        pending = await asyncio.to_thread(rob_run_state.pending_count, C.DB_FILE, guild_id)
        now = time.time()
        if state is None:
            detail = "🕒 بانتظار أول فحص؛ لن تُنشر أي بيانات قبل اكتمال التحقق."
        elif state.get("source_fingerprint") != source.fingerprint:
            detail = "⚠️ تغيّر تعريف المصدر عن النسخة المعتمدة؛ يلزم قرار إعادة تهيئة ومراجعة يدويان."
        elif not state.get("last_success_at"):
            detail = f"⚠️ لم ينجح أي فحص بعد. آخر رمز خطأ: `{state.get('last_error_code') or 'none'}`."
        elif now - state["last_success_at"] > C.ROB_RUN_MAX_STALE_SECONDS:
            detail = (f"🚨 المصدر متقادم؛ آخر نجاح {_relative_time(state['last_success_at'])}. "
                      "ستبقى آخر نسخة معتمدة كما هي.")
        else:
            detail = (f"✅ الفحص مفعّل؛ آخر نجاح {_relative_time(state['last_success_at'])}. "
                      f"موعد الفحص الدوري كل 12 ساعة؛ الطلب محكوم بمهلة {C.ROB_RUN_REQUEST_TIMEOUT_SECONDS}s "
                      f"و{C.ROB_RUN_MAX_RESPONSE_BYTES:,} بايت كحد أقصى.")
            if state.get("consecutive_failures"):
                detail += f" إخفاقات متتالية: {state['consecutive_failures']}."
        detail += f"\n🧑‍⚖️ مراجعات معلّقة: **{pending}** (تنبيه المراجعة بعد 24 ساعة)."
        if state and state.get("last_error_code"):
            detail += f"\nرمز آخر فشل: `{state['last_error_code']}`؛ لم تُستبدل النسخة السليمة."
        embed.description = detail
        return C.bidi_fix_embed(embed)

    def _review_embed(self, review, pending_total):
        stale_source = review["latest_hash_seen"] != review["candidate_hash"]
        body = [
            f"**Review #{review['review_id']} · {review['section']}**",
            f"Candidate: `{review['candidate_hash'][:12]}` · current base: `{review['base_hash'][:12]}`",
            f"Staged {_relative_time(review['created_at'])} · reviewer due {_relative_time(review['review_due_at'])}",
            f"Pending reviews: {pending_total}",
        ]
        if review["base_hash"] == review["candidate_hash"]:
            body.append(
                "🆕 Initial baseline: explicit approval is required before any source data appears in the card."
            )
        if stale_source:
            body.append("⚠️ المصدر تغيّر بعد إعداد المرشّح؛ الموافقة متوقفة حتى يظهر تطابق جديد في الفحص الدوري.")
        if review["delivery_state"] in ("unknown", "in_progress"):
            body.append("⚠️ نتيجة تعديل بطاقة سابقة غير محسومة؛ الخيار سيعيد المحاولة في البطاقات نفسها أو يستعيد النسخة المعتمدة.")
        embed = discord.Embed(
            title=f"مراجعة تغيير ROB RUN | {review['section']}",
            description="\n".join(body), color=0xB7791F,
        )
        embed.add_field(name="العنوان المقترح | Candidate", value=_safe_untrusted_text(review["title"], 250), inline=False)
        embed.add_field(name="ملخص الفروق | Diff", value=_safe_untrusted_text(review["diff_summary"], 1000), inline=False)
        excerpt = _safe_untrusted_text(review["candidate_text"] or "", 850)
        if len(review["candidate_text"] or "") > 850:
            excerpt += "…"
        embed.add_field(name="مقتطف المصدر | Excerpt", value=excerpt or "(empty)", inline=False)
        safe_link = _safe_source_link(review["source_url"])
        source_value = f"[فتح الرابط المسموح]({safe_link})" if safe_link else "الرابط مخفي حتى التحقق من المضيف المسموح."
        embed.add_field(name="المصدر | Source", value=source_value, inline=False)
        embed.set_footer(text="الإجراء لا ينشئ رسالة جديدة؛ الموافقة تعدّل البطاقات المسجّلة فقط.")
        return C.bidi_fix_embed(embed)

    @rob.command(name="sources", description="📚 فتح فهرس مصادر ROB RUN الموثّق")
    @app_commands.guild_only()
    async def sources(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            embed=start_embed(), view=RobRunLinksView(section="home"), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @rob.command(name="api", description="📡 عرض JSON من واجهات MetaForge ROB RUN")
    @app_commands.guild_only()
    @app_commands.describe(
        endpoint="مسار ROB RUN الموثّق من MetaForge",
        search="اختياري: ابحث نصيًا داخل الاستجابة (حتى 100 حرف)",
        region="مطلوب فقط لسجل الخادم؛ استخدم قيمة region من قائمة الخوادم",
        server_id="مطلوب فقط لسجل الخادم؛ استخدم id كما يظهر في قائمة الخوادم",
    )
    @app_commands.choices(endpoint=[
        app_commands.Choice(name="Players · عدد اللاعبين", value="players"),
        app_commands.Choice(name="Servers · حالة الخوادم", value="servers"),
        app_commands.Choice(name="Items · العناصر", value="items"),
        app_commands.Choice(name="Weapons · الأسلحة", value="weapons"),
        app_commands.Choice(name="Heists · السرقات", value="heists"),
        app_commands.Choice(name="Shipments · الشحنات", value="shipments"),
        app_commands.Choice(name="Realm · قواعد العالم", value="realm"),
        app_commands.Choice(name="Server history · سجل خادم", value="server-history"),
    ])
    async def api_data(
        self,
        interaction: discord.Interaction,
        endpoint: app_commands.Choice[str],
        search: str | None = None,
        region: str | None = None,
        server_id: str | None = None,
    ):
        endpoint_value = endpoint.value
        if search is not None and len(search) > 100:
            return await interaction.response.send_message(
                "اجعل عبارة البحث 100 حرف أو أقل.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        try:
            rob_run_api.endpoint_path(endpoint_value, region=region, server_id=server_id)
        except rob_run_api.RobRunApiError as exc:
            return await interaction.response.send_message(
                _rob_run_api_error_text(exc.code), ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        query = search.strip() if search and search.strip() else None
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await self._api_client.fetch(
                endpoint_value, region=region, server_id=server_id,
            )
            pages = rob_run_api.json_pages(result.payload, query=query)
        except rob_run_api.RobRunApiError as exc:
            return await interaction.edit_original_response(
                content=(f"⚠️ {_rob_run_api_error_text(exc.code)} "
                         f"[توثيق MetaForge API]({rob_run_api.API_DOCS_URL})"),
                embed=None, view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        if not pages:
            return await interaction.edit_original_response(
                content=("لم أجد نصًا مطابقًا في استجابة JSON الحالية. "
                         f"[مصدر MetaForge]({rob_run_api.ATTRIBUTION_URL})"),
                embed=None, view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        view = RobRunApiView(interaction.user.id, endpoint_value, pages, result)
        await interaction.edit_original_response(
            content=None,
            embed=rob_run_api_embed(endpoint_value, pages, 0, result),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @rob.command(name="collections", description="📦 تصفّح وابحث في مجموعات ROB RUN")
    @app_commands.guild_only()
    @app_commands.describe(search="اختياري: ابحث باسم مجموعة أو عنصر (حتى 100 حرف)")
    async def collections(self, interaction: discord.Interaction, search: str | None = None):
        if search is not None and len(search) > 100:
            return await interaction.response.send_message(
                "⚠️ اجعل عبارة البحث 100 حرف أو أقل.", ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        query = search.strip() if search and search.strip() else None
        results = rob_run_catalog.search_collections(query)
        if not results:
            safe_query = discord.utils.escape_markdown(query or "")[:100]
            return await interaction.response.send_message(
                f"لا توجد نتائج لـ `{safe_query}` في الفهرس المحلي."
                f" الفهرس جزئي ({len(rob_run_catalog.COLLECTIONS)}/"
                f"{rob_run_catalog.EXPECTED_COLLECTION_COUNT})، وقد يكون العنصر ضمن المجموعات غير المدخلة: "
                f"{', '.join(rob_run_catalog.MISSING_COLLECTIONS)}. افتح المصدر للتحقق.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )
        view = RobRunCollectionsView(interaction.user.id, results, query=query)
        await interaction.response.send_message(
            embed=collections_catalog_embed(results, page=0, query=query),
            view=view, ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @rob.command(name="database", description="🔎 فتح قاعدة عناصر ROB RUN")
    @app_commands.guild_only()
    async def database(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            embed=database_embed(), view=RobRunLinksView(section="database"), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @rob.command(name="maps", description="🗺️ فتح خرائط ROB RUN التفاعلية")
    @app_commands.guild_only()
    async def maps(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            embed=maps_embed(), view=RobRunLinksView(section="maps"), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @rob.command(name="sync", description="🔄 عرض حالة مزامنة بيانات ROB RUN")
    @app_commands.guild_only()
    async def sync_status(self, interaction: discord.Interaction):
        if interaction.guild is None:
            return await interaction.response.send_message("للسيرفرات فقط.", ephemeral=True)
        await interaction.response.send_message(
            embed=await self._status_embed(interaction.guild.id),
            view=RobRunLinksView(section="updates"), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @rob.command(name="review", description="🧑‍⚖️ معاينة واعتماد أو رفض تغيير ROB RUN")
    @app_commands.guild_only()
    @app_commands.default_permissions(ban_members=True)
    async def review(self, interaction: discord.Interaction):
        if interaction.guild is None or not self._is_reviewer(interaction):
            return await interaction.response.send_message(
                "❌ هذا المسار للمراجعين الموثوقين فقط. | Trusted reviewer required.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        ready, reason = await asyncio.to_thread(rob_run_state.schema_status, C.DB_FILE)
        if not ready:
            return await interaction.response.send_message(
                f"⏸️ لا توجد مراجعات قابلة للتنفيذ؛ الترحيل اليدوي غير جاهز (`{reason}`).",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        try:
            reviews = await asyncio.to_thread(rob_run_state.list_reviews, C.DB_FILE, interaction.guild.id)
            total = await asyncio.to_thread(rob_run_state.pending_count, C.DB_FILE, interaction.guild.id)
        except (OSError, ValueError, TypeError):
            log.exception("ROB RUN review queue could not be read")
            return await interaction.response.send_message(
                "⚠️ تعذرت قراءة طابور المراجعة؛ لم يتغير شيء.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        if not reviews:
            return await interaction.response.send_message(
                "✅ لا توجد تغييرات معلّقة للمراجعة. | No pending ROB RUN changes.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        review = reviews[0]
        await interaction.response.send_message(
            embed=self._review_embed(review, total),
            view=RobRunReviewView(self, interaction.guild.id, review["review_id"],
                                  delivery_state=review["delivery_state"]),
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )


__all__ = [
    "METAFORGE_HOME", "METAFORGE_COLLECTIONS", "METAFORGE_DATABASE", "METAFORGE_DATABASE_ALL",
    "METAFORGE_MAPS", "METAFORGE_LOOTY_BAY", "METAFORGE_SALES_CENTER", "METAFORGE_LENNYS_MOTEL",
    "METAFORGE_PRISON", "METAFORGE_SETTLEMENTS", "METAFORGE_HEISTS", "METAFORGE_SHIPMENTS",
    "METAFORGE_LOOT", "METAFORGE_WORKBENCHES", "METAFORGE_CARGO", "METAFORGE_WEAPONS",
    "METAFORGE_JAIL_TIME", "METAFORGE_ROULETTE", "METAFORGE_TERMS", "RobRunLinksView",
    "RobRunReviewView", "RobRunCollectionsView", "RobRunCollectionDetailView", "RobRunApiView",
    "RobRunDeliveryError", "start_embed", "collections_embed", "collections_catalog_embed",
    "collection_detail_embed", "rob_run_api_embed", "database_embed", "maps_embed", "updates_embed",
    "panel_specs", "RobRun",
]
