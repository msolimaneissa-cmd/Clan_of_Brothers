"""Arabic-first BiDi formatting for Discord text and embed surfaces."""
import re
import unicodedata

# ── تنسيق النصوص ومراعاة اتجاه العربية والإنجليزية داخل ديسكورد ──
# ── محرّك اتجاه عربي أولًا للنصوص المختلطة وفق Unicode BiDi UAX #9 ──
_BIDI_AR = r"\u0600-\u06FF\u0750-\u077F\u0870-\u089F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF\U0001EE00-\U0001EEFF"
_BIDI_AR_RX = re.compile(rf"[{_BIDI_AR}]")
# تشمل الحروف اللاتينية العادية والمزخرفة رياضيًا؛ لا تشمل الأرقام المزخرفة.
_BIDI_LATIN_RX = re.compile(r"[A-Za-z\u00C0-\u024F\U0001D400-\U0001D6A3]")
_BIDI_LATIN_EXT_RX = re.compile(r"[A-Za-z\u00C0-\u024F\U0001D400-\U0001D7FF]")
_BIDI_AR_RUN_RX = re.compile(rf"[{_BIDI_AR}]+(?:[ \t]+[{_BIDI_AR}]+)*")
_BIDI_MD_PREFIX_RX = re.compile(r"^(\s*(?:(?:-\#\s+)|(?:#{1,3}\s+)|(?:>\s+)|(?:-\s+))*)")
# يحمي الروابط والمنشنات والأوامر والهاشتاغات والأرقام، بما فيها الأرقام العربية،
# ثم يعزل كل مقطع لاتيني/رقمي بـ LRI/PDI داخل سياق السطر RTL.
_BIDI_LATIN = r"A-Za-z\u00C0-\u024F0-9\u0660-\u0669\u06F0-\u06F9\U0001D400-\U0001D7FF"
_BIDI_DIGITS = r"0-9\u0660-\u0669\u06F0-\u06F9"
_BIDI_TOKEN_RX = re.compile(
    rf"(https?://\S+|```[\s\S]*?```|`[^`\n]+`|"
    rf"<[@#&:!{_BIDI_LATIN}_]+>|@(?:everyone|here)|"
    rf"#[{_BIDI_LATIN}_]+|"
    rf"/[{_BIDI_LATIN}][{_BIDI_LATIN}_./+\-:]*|"
    rf"[{_BIDI_DIGITS}]+(?:[.,:/\-][{_BIDI_DIGITS}]+)*|"
    rf"[{_BIDI_LATIN}]+(?:[ \t]+[{_BIDI_LATIN}_][{_BIDI_LATIN}_.+/#-]*)*)"
)
_RLM = "\u200f"   # Right-to-Left Mark (تثبيت اتجاه السطر العربي RTL)
_LRM = "\u200e"   # Left-to-Right Mark (تثبيت اتجاه السطر الإنجليزي/الروابط LTR)
_LRI = "\u2066"   # Left-to-Right Isolate (عزل مقطع إنجليزي داخل سطر عربي)
_RLI = "\u2067"   # Right-to-Left Isolate (عزل مقطع عربي داخل سطر إنجليزي)
_PDI = "\u2069"   # Pop Directional Isolate


# يزيل حتى محارف التحكم الاتجاهي القوية التي قد تُستخدم لإخفاء/قلب ترتيب النص.
_BIDI_CLEAN_RX = re.compile(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def _english_first_if_bilingual(line: str) -> str:
    """Keep logical source order; an RTL paragraph places the English run on the left."""
    return line


def _has_arabic_letter(text: str) -> bool:
    return any(
        _BIDI_AR_RX.fullmatch(char) and unicodedata.category(char).startswith("L")
        for char in text
    )


def bidi_fix(text: str | None, force_dir: str | None = None) -> str:
    """Format Arabic-first mixed lines according to Unicode Bidirectional Algorithm UAX #9.

    Any line containing an Arabic letter gets a strong RTL context, regardless of
    whether it contains more Latin text. Latin runs, identifiers, hashtags,
    mentions, and numbers are isolated LTR; English-only lines stay LTR. A
    standalone URL keeps an LRM so Discord link previews remain intact. The
    formatter is idempotent, strips untrusted directional controls, and leaves
    fenced code content otherwise unchanged.
    """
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

        # Detect strong Arabic letters instead of counting punctuation or digits as RTL.
        # Exclude URLs/code but keep mentions and numeric identifiers as LTR evidence.
        probe = re.sub(r"https?://\S+|```[\s\S]*?```|`[^`\n]+`", "", body)
        has_arabic = _has_arabic_letter(probe)
        has_ltr = bool(
            _BIDI_LATIN_EXT_RX.search(probe)
            or re.search(rf"[{_BIDI_DIGITS}\U0001D7CE-\U0001D7FF]", probe)
        )

        if not has_arabic and not has_ltr:
            out_lines.append(prefix + body)
            continue

        if force_dir == "rtl":
            use_rtl = True
        elif force_dir == "ltr":
            use_rtl = False
        else:
            # Arabic wins as the paragraph base even when Latin text is longer.
            use_rtl = has_arabic

        if use_rtl:
            fixed_body = _BIDI_TOKEN_RX.sub(
                lambda m: f"{_LRI}{m.group(0)}{_PDI}", body)
            out_lines.append(prefix + _RLM + fixed_body)
        else:
            # LTR context isolates embedded Arabic and direction-sensitive identifiers.
            fixed_body = (_BIDI_AR_RUN_RX.sub(
                lambda m: f"{_RLI}{m.group(0)}{_PDI}", body) if has_arabic else body)

            def _iso_special_ltr(m: re.Match) -> str:
                token = m.group(0)
                if token.startswith(("<", "#", "@", "/")):
                    return f"{_LRI}{token}{_PDI}"
                return token

            fixed_body = _BIDI_TOKEN_RX.sub(_iso_special_ltr, fixed_body)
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


def bidi_fit(text: str | None, limit: int) -> str:
    """Keep the BiDi controls intact while fitting formatted text to a platform limit."""
    if type(limit) is not int or limit < 0:
        raise ValueError("Invalid text limit")
    if not text or limit == 0:
        return ""
    if not isinstance(text, str):
        text = str(text)
    fixed = bidi_fix(text)
    if len(fixed) <= limit:
        return fixed

    clean = _BIDI_CLEAN_RX.sub("", text)
    low, high = 0, len(clean)
    best = ""
    while low <= high:
        middle = (low + high) // 2
        candidate = bidi_fix(clean[:middle].rstrip())
        if len(candidate) <= limit:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best or _BIDI_CLEAN_RX.sub("", clean[:limit])


def bidi_name(text: str | None, limit: int = 100) -> str:
    """Fit a Discord channel name, adding BiDi controls only when Arabic is present."""
    if type(limit) is not int or limit < 0:
        raise ValueError("Invalid name limit")
    visible = _BIDI_CLEAN_RX.sub("", str(text or ""))
    if _has_arabic_letter(visible):
        return bidi_fit(visible, limit)
    return visible[:limit]


CREATOR_SIGNATURE = "صنع بـ ❤️ من Sam Official • #1_sam"


def append_creator_signature(footer_text: str | None = "", limit: int = 2048) -> str:
    """Append the exact creator signature without exceeding Discord's footer limit."""
    if type(limit) is not int or limit < 1:
        raise ValueError("Invalid footer limit")
    visible = _BIDI_CLEAN_RX.sub("", str(footer_text or "")).rstrip()
    if CREATOR_SIGNATURE in visible:
        fixed = bidi_fix(visible)
        if len(fixed) <= limit:
            return fixed
        # A previously signed footer is already complete; let the fitting helper
        # preserve its visible prefix without duplicating or splitting controls.
        return bidi_fit(visible, limit)

    def _candidate(prefix: str) -> str:
        source = f"{prefix.rstrip()}\n{CREATOR_SIGNATURE}" if prefix.strip() else CREATOR_SIGNATURE
        return bidi_fix(source)

    minimum = _candidate("")
    if len(minimum) > limit:
        raise ValueError("Footer limit is too small for the creator signature")
    fixed = _candidate(visible)
    if len(fixed) <= limit:
        return fixed

    low, high = 0, len(visible)
    best = minimum
    while low <= high:
        middle = (low + high) // 2
        candidate = _candidate(visible[:middle])
        if len(candidate) <= limit:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best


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
