"""هوية الألواح الموحّدة — Unified Panel Identity for Clan of Brothers.

النظام التصميمي الموحّد لكل ما يخرج من البوت (لوحات مثبتة، أدلة، بطاقات، تقارير):

بُنية كل لوحة (Arabic-first، الأساس RTL والإنجليزية جُزُر LTR معزولة):
    ┌ AUTHOR      اسم السيرفر + أيقونة السيرفر (يُضاف تلقائيًا عند النشر)
    ├ TITLE       <إيموجي> <عنوان عربي قوي> ｜ <EN name>
    ├ RULE        ━━━━━━━━━━━━━━━━ (فاصل افتتاحي ثابت)
    ├ INTRO       جملة افتتاحية قصيرة تحدد وظيفة اللوحة
    ├ SECTIONS    ▌ <عنوان القسم> — رأس قسم بارز
    ├ LISTS       ◆ نقطة رئيسية • تفصيل فرعي 1️⃣..🔟 خطوات مرقمة
    ├ BADGES      🟢 متاح 🟡 قيد المراجعة 🔴 متوقف ⚪ خاص
    ├ CTA         ✦ <تعليمات الأزرار> — آخر سطر دائمًا عند وجود أزرار
    └ FOOTER      <إرشاد> + توقيع الصانع + وسم CB-PANEL + توقيت ديناميكي

الألوان دلالية ثابتة من PANEL_COLORS، والاتجاهات تُدار حصريًا عبر
bidi_utils (UAX #9): أي سطر فيه حرف عربي أساسه RTL والعناصر اللاتينية
(أوامر/روابط/منشنات/أرقام) معزولة LRI/PDI داخل السطر، والأسطر الإنجليزية
الصرفة تبقى LTR. كل الدوال idempotent وآمنة على نصوص المستخدمين.
"""
from __future__ import annotations

from bidi_utils import bidi_fix_embed, append_creator_signature, CREATOR_SIGNATURE

# ══════════════════ لوحة الألوان الدلالية (ثابتة على كل السيرفر) ══════════════════
PANEL_COLORS: dict[str, int] = {
    "primary":  0x5865F2,  # لوحات النظام والروومات — الأزرق الملكي
    "success":  0x2ECC71,  # التفعيل/النجاح/المتجر — الأخضر
    "warning":  0xF1C40F,  # القوانين والتنبيهات الذهبية
    "danger":   0xE74C3C,  # الأمن والتذاكر والعقوبات — الأحمر
    "info":     0x00D4FF,  # أدلة الأعضاء والواجهات السريعة — السماوي
    "social":   0xFF69B4,  # البطاقات الاجتماعية — الوردي
    "invite":   0xFFB830,  # بوابة الدعوات — العنبري
    "hangout":  0x9B59B6,  # الروومات الترفيهية — البنفسجي
    "orange":   0xFF8C2A,  # الترحيب والمستويات — البرتقالي
    "roles":    0x3498DB,  # لوحة الدول — الأزرق الهادئ
    "neutral":  0x95A5A6,  # السجلات والرسائل المحايدة
}

# ══════════════════ عناصر الزخرفة الثابتة ══════════════════
_RULE_CHAR = "━"
_RULE_THIN_CHAR = "─"

BADGE_OK = "🟢"
BADGE_WAIT = "🟡"
BADGE_OFF = "🔴"
BADGE_PRIVATE = "⚪"
CTA_CHAR = "✦"
SECTION_CHAR = "▌"
BULLET_CHAR = "◆"
SUB_BULLET_CHAR = "•"
_STEP_EMOJI = ("1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟")


def panel_rule(width: int = 24) -> str:
    """فاصل افتتاحي ثابت تحت العنوان — يوحد رأس كل اللوحات."""
    if not isinstance(width, int) or not 4 <= width <= 64:
        raise ValueError("Invalid panel rule width")
    return _RULE_CHAR * width


def panel_thin_rule(width: int = 20) -> str:
    """فاصل رفيع بين الأقسام داخل القيمة نفسها."""
    if not isinstance(width, int) or not 4 <= width <= 64:
        raise ValueError("Invalid panel thin rule width")
    return _RULE_THIN_CHAR * width


def panel_section(title: str, icon: str = SECTION_CHAR) -> str:
    """رأس قسم بارز: ▌ العنوان — يظل RTL لأن العنوان عربي."""
    clean = str(title or "").strip()
    return f"{icon} **{clean}**" if clean else ""


def panel_bullets(items, char: str = BULLET_CHAR) -> str:
    """نقاط رئيسية متسقة — سطر لكل عنصر؛ العناصر الفارغة تُسقط."""
    lines = [f"{char} {str(item).strip()}" for item in (items or ()) if str(item).strip()]
    return "\n".join(lines)


def panel_sub_bullets(items, char: str = SUB_BULLET_CHAR) -> str:
    """تفاصيل فرعية تحت نقطة رئيسية."""
    lines = [f"  {char} {str(item).strip()}" for item in (items or ()) if str(item).strip()]
    return "\n".join(lines)


def panel_steps(items) -> str:
    """خطوات تنفيذ مرقمة بإيموجي حتى 10 ثم أرقام عادية بعد ذلك."""
    out = []
    for index, item in enumerate(items or (), start=1):
        text = str(item).strip()
        if not text:
            continue
        marker = _STEP_EMOJI[index - 1] if index <= len(_STEP_EMOJI) else f"{index}."
        out.append(f"{marker} {text}")
    return "\n".join(out)


def panel_badge(state: str, label: str) -> str:
    """شارة حالة موحّدة: ok/wait/off/private."""
    icons = {"ok": BADGE_OK, "wait": BADGE_WAIT, "off": BADGE_OFF, "private": BADGE_PRIVATE}
    icon = icons.get(str(state or "").strip().lower(), BADGE_PRIVATE)
    return f"{icon} **{str(label or '').strip()}**"


def panel_cta(text: str) -> str:
    """سطر الدعوة للتفاعل — يُكتب آخر وصف اللوحة دائمًا عند وجود أزرار."""
    clean = str(text or "").strip()
    return f"{CTA_CHAR} **{clean}**" if clean else ""


def panel_kv(icon: str, label: str, value: str) -> str:
    """سطر معلومة موحّد: <إيموجي> **التسمية:** القيمة — تسميات كل اللوحات متشابهة."""
    return f"{icon} **{str(label or '').strip()}:** {str(value or '').strip()}"


def panel_footer(text: str, *, limit: int = 2048) -> str:
    """فوتر موحّد: نص الإرشاد + توقيع الصانع (بلا تكرار وضمن حد ديسكورد)."""
    if not isinstance(limit, int) or limit < 1:
        raise ValueError("Invalid footer limit")
    return append_creator_signature(str(text or ""), limit=limit)


def style_panel_embed(embed, *, server_name: str, guild=None):
    """تلميع نهائي موحّد لأي لوحة قبل نشرها (بصمة ثابتة عبر الاستدعاءات المتكررة).

    يضيف الحد الأدنى من الهوية دون المساس بمحتوى اللوحة:
      1) لافتة الكاتب (اسم السيرفر + أيقونته) إن لم توجد.
      2) توقيت ديناميكي إن لم يوجد (خارج البصمة في _panel_fingerprint).
      3) توقيع الصانع في الفوتر إن لم يكن موجودًا.
      4) تمرير BiDi نهائي على كل نصوص الإيمبد.
    أي عنصر حدّده صانع اللوحة بنفسه يبقى كما هو دون استبدال.
    """
    if embed is None:
        return embed
    import discord  # استيراد محلي — نفس نمط config.py

    try:
        author = getattr(embed, "author", None)
        if not getattr(author, "name", None):
            icon_url = None
            if guild is not None:
                icon = getattr(guild, "icon", None)
                icon_url = getattr(icon, "url", None) if icon is not None else None
            embed.set_author(name=str(server_name or "Clan of Brothers"), icon_url=icon_url)
        if embed.timestamp is None:
            embed.timestamp = discord.utils.utcnow()
        footer = getattr(embed, "footer", None)
        footer_text = str(getattr(footer, "text", "") or "")
        if CREATOR_SIGNATURE not in footer_text:
            embed.set_footer(
                text=panel_footer(footer_text, limit=2048),
                icon_url=getattr(footer, "icon_url", None))
    except Exception:  # noqa: BLE001 — التلميع لا يُسقط نشر اللوحة أبدًا
        pass
    return bidi_fix_embed(embed)
