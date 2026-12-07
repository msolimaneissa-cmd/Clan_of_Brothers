"""Arabic/English BiDi formatting, moved unchanged from config."""
import re

# ── تنسيق النصوص ومراعاة اتجاه العربية والإنجليزية داخل ديسكورد ──
# ── محرّك تصحيح اتجاه العربي (RTL) والإنجليزي (LTR) داخل ديسكورد (Dominant-Language Unicode BiDi UAX #9) ──
_BIDI_AR = r"\u0600-\u06FF\u0750-\u077F\u0870-\u089F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF\U0001EE00-\U0001EEFF"
_BIDI_AR_RX = re.compile(rf"[{_BIDI_AR}]")
# تشمل الحروف اللاتينية العادية والمزخرفة رياضيًا؛ لا تشمل الأرقام المزخرفة.
_BIDI_LATIN_RX = re.compile(r"[A-Za-z\u00C0-\u024F\U0001D400-\U0001D6A3]")
_BIDI_LATIN_EXT_RX = re.compile(r"[A-Za-z\u00C0-\u024F\U0001D400-\U0001D7FF]")
_BIDI_AR_RUN_RX = re.compile(rf"[{_BIDI_AR}]+(?:[ \t]+[{_BIDI_AR}]+)*")
_BIDI_MD_PREFIX_RX = re.compile(r"^(\s*(?:(?:-\#\s+)|(?:#{1,3}\s+)|(?:>\s+)|(?:-\s+))*)")
# يحمي الروابط ومنشنات ديسكورد وأكواد السطر الواحد ويفصل المقاطع اللاتينية بـ LRI/PDI
# تضمين الحروف اللاتينية المزخرفة رياضيًا (مثل 𝗥𝗨𝗟𝗘𝗦) حتى لا تكسر اتجاه السطر العربي.
_BIDI_LATIN = r"A-Za-z\u00C0-\u024F0-9\U0001D400-\U0001D7FF"
_BIDI_TOKEN_RX = re.compile(
    rf"(https?://\S+|```[\s\S]*?```|`[^`\n]+`|<[@#&:{_BIDI_LATIN}_]+>|"
    rf"/?[{_BIDI_LATIN}][{_BIDI_LATIN}_./+\-:#]*(?:[ \t]+/?[{_BIDI_LATIN}_][{_BIDI_LATIN}_./+\-:#]*)*)"
)
_RLM = "\u200f"   # Right-to-Left Mark (تثبيت اتجاه السطر العربي RTL)
_LRM = "\u200e"   # Left-to-Right Mark (تثبيت اتجاه السطر الإنجليزي/الروابط LTR)
_LRI = "\u2066"   # Left-to-Right Isolate (عزل مقطع إنجليزي داخل سطر عربي)
_RLI = "\u2067"   # Right-to-Left Isolate (عزل مقطع عربي داخل سطر إنجليزي)
_PDI = "\u2069"   # Pop Directional Isolate


# يزيل حتى محارف التحكم الاتجاهي القوية التي قد تُستخدم لإخفاء/قلب ترتيب النص.
_BIDI_CLEAN_RX = re.compile(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _english_first_if_bilingual(line: str) -> str:
    """إذا كان النص العربي ثم فاصل ثم إنجليزي فقط، يعرض الإنجليزي أولًا والعربي أخيرًا."""
    if line.count("|") + line.count("｜") != 1 or any(mark in line for mark in ("`", "http://", "https://")):
        return line
    parts = re.split(r"\s*[|｜]\s*", line, maxsplit=1)
    if len(parts) != 2:
        return line
    left, right = parts
    left_has_ar = bool(_BIDI_AR_RX.search(left))
    right_has_ar = bool(_BIDI_AR_RX.search(right))
    left_has_en = bool(_BIDI_LATIN_EXT_RX.search(left))
    right_has_en = bool(_BIDI_LATIN_EXT_RX.search(right))
    if left_has_ar and right_has_en and not left_has_en and not right_has_ar:
        return f"{right.strip()} | {left.strip()}"
    return line


def bidi_fix(text: str | None, force_dir: str | None = None) -> str:
    """يصحّح اتجاه النصوص المختلطة عربي (RTL) + إنجليزي (LTR) داخل ديسكورد حسب اللغة المسيطرة على كل سطر:
    - سطر تغلب عليه العربية (ar >= en) أو force_dir='rtl': يثبّت RTL بعلامة RLM ويعزل المقاطع اللاتينية بـ LRI...PDI.
    - سطر تغلب عليه الإنجليزية (en > ar) أو force_dir='ltr': يثبّت LTR بعلامة LRM ويعزل أي مقطع عربي داخله بـ RLI...PDI.
    - سطر رابط مستقل: يثبّت بعلامة LRM فقط لكي يظهر Invite/Link Preview بشكل سليم في ديسكورد وواتساب.
    - Idempotent بالكامل، ويحافظ على كتل الكود دون تنسيقها مع إزالة محارف التحكم الاتجاهي الخطرة."""
    if not text or not isinstance(text, str):
        return text or ""
    out_lines = []
    in_fence = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            out_lines.append(_BIDI_CLEAN_RX.sub("", line))
            continue
        if in_fence:
            out_lines.append(_BIDI_CLEAN_RX.sub("", line))
            continue
        if not stripped:
            out_lines.append(line)
            continue

        m_pre = _BIDI_MD_PREFIX_RX.match(line)
        prefix = m_pre.group(1) if m_pre else ""
        # تنظيف أي علامات BiDi سابقة لضمان Idempotency 100% ومنع التداخل المزدوج
        body = _BIDI_CLEAN_RX.sub("", line[len(prefix):])
        body = _english_first_if_bilingual(body)
        body_s = body.strip()

        # رابط مستقل في سطر لوحده: LTR نظيف بدون عوازل إضافية للحفاظ على معاينة الرابط
        if body_s.startswith(("http://", "https://")) and " " not in body_s:
            out_lines.append(prefix + _LRM + body_s)
            continue

        # حساب اللغة المسيطرة بعد استبعاد الروابط والمنشنات وأكواد السطر
        probe = re.sub(r"https?://\S+|`[^`\n]+`|<[@#&:a-zA-Z0-9_]+>", "", body)
        ar_cnt = len(_BIDI_AR_RX.findall(probe))
        en_cnt = len(_BIDI_LATIN_RX.findall(probe))

        if ar_cnt == 0 and en_cnt == 0:
            out_lines.append(prefix + body)
            continue

        if force_dir == "rtl":
            use_rtl = True
        elif force_dir == "ltr":
            use_rtl = False
        else:
            use_rtl = (ar_cnt > 0 and ar_cnt >= en_cnt)

        if use_rtl:
            # اتجاه RTL مع عزل المقاطع اللاتينية والروابط داخل السطر بـ LRI...PDI
            def _iso_ltr(m: re.Match) -> str:
                tok = m.group(0)
                if tok.startswith(("```", "<")):
                    return tok
                return f"{_LRI}{tok}{_PDI}"

            fixed_body = _BIDI_TOKEN_RX.sub(_iso_ltr, body)
            out_lines.append(prefix + _RLM + fixed_body)
        else:
            # اتجاه LTR مع عزل أي مقطع عربي داخله بـ RLI...PDI
            if ar_cnt > 0:
                fixed_body = _BIDI_AR_RUN_RX.sub(lambda m: f"{_RLI}{m.group(0)}{_PDI}", body)
            else:
                fixed_body = body
            out_lines.append(prefix + _LRM + fixed_body)
    return "\n".join(out_lines)


def _bidi_fit(text: str, limit: int) -> str:
    """يضيف علامات الاتجاه ما دام ذلك لا يقطع نصًا صالحًا تحت حد Discord."""
    fixed = bidi_fix(text)
    if len(fixed) <= limit:
        return fixed
    if len(text) <= limit:
        return text
    # إذا كان النص الأصلي أطول من الحد أصلًا، نقصّه قبل أي عزل لتجنّب قطع علامة اتجاه.
    return _BIDI_CLEAN_RX.sub("", text[:limit])


def bidi_fix_embed(embed):
    """يطبّق bidi_fix على كل النصوص المرئية في الإيمبد، بما فيها اسم الكاتب."""
    if embed is None:
        return embed
    try:
        if embed.title:
            embed.title = _bidi_fit(embed.title, 256)
        if embed.description:
            embed.description = _bidi_fit(embed.description, 4096)
        if getattr(embed, "author", None) and embed.author.name:
            embed.set_author(
                name=_bidi_fit(embed.author.name, 256),
                url=embed.author.url or None,
                icon_url=embed.author.icon_url or None,
            )
        if getattr(embed, "footer", None) and embed.footer.text:
            embed.set_footer(text=_bidi_fit(embed.footer.text, 2048), icon_url=embed.footer.icon_url)
        for idx, f in enumerate(list(embed.fields)):
            embed.set_field_at(
                idx,
                name=_bidi_fit(f.name, 256),
                value=_bidi_fit(f.value, 1024),
                inline=f.inline,
            )
    except Exception:  # noqa: BLE001, S110 — preserve formatter fallback
        pass
    return embed


def bilingual_text(arabic: str, english: str) -> str:
    """يعرض كل لغة في قسم مستقل وواضح، مع إبراز هادئ للنص الإنجليزي."""
    sections = []
    ar = (arabic or "").strip()
    en = (english or "").strip()
    if ar:
        sections.append(f"### 🇪🇬 العربية\n{ar}")
    if en:
        quoted_en = "\n".join(f"> {line}" if line.strip() else ">" for line in en.splitlines())
        sections.append(f"### 🇬🇧 ENGLISH\n{quoted_en}")
    return "\n\n".join(sections)
