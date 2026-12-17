"""Render complete, branded panel copy as a legible looping Discord GIF."""
from __future__ import annotations

import hashlib
import io
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

import arabic_reshaper
from bidi.algorithm import get_display
from PIL import Image, ImageDraw, ImageFont

_WIDTH = 960
_PAD = 52
_BG = (12, 16, 23)
_CARD = (20, 26, 36)
_WHITE = (244, 247, 252)
_MUTED = (167, 179, 196)
_ROOT = Path(__file__).resolve().parent
_LOGO = _ROOT / "assets" / "cb_logo.png"
_FONTS = _ROOT / "assets" / "fonts"
_NORMAL_FONT = _FONTS / "DejaVuSans.ttf"
_BOLD_FONT = _FONTS / "DejaVuSans-Bold.ttf"
_MARKER_RE = re.compile(r"^CB-PANEL(?:-ATTEMPT)?:v1:")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)]+)\)")
_MD_RE = re.compile(r"(?:\*\*|__|~~|\*|_|`{1,3})")


def _clean_text(value: str) -> str:
    text = str(value or "")
    text = _MD_LINK_RE.sub(r"\1 — \2", text)
    text = _MD_RE.sub("", text)
    text = text.replace("\r", "").replace("\u200b", "")
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return text.strip()


def _display(text: str) -> str:
    return get_display(arabic_reshaper.reshape(text))


def _without_emoji(text: str) -> str:
    # Emoji already have a visual role in the design; dropping them avoids missing
    # glyph boxes while retaining every word, number, URL, and punctuation mark.
    return "".join(ch for ch in text
                   if unicodedata.category(ch) not in {"So", "Cs", "Me"}
                   and ch not in {"\ufe0e", "\ufe0f"})


def _wrap(text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    text = _without_emoji(_clean_text(text))
    if not text:
        return []
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if font.getlength(_display(candidate)) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
            current = ""
        # Long URLs / identifiers wrap at characters rather than being truncated.
        piece = ""
        for char in word:
            candidate = piece + char
            if piece and font.getlength(_display(candidate)) > max_width:
                lines.append(piece)
                piece = char
            else:
                piece = candidate
        current = piece
    if current:
        lines.append(current)
    return lines


def _extract(embed, view) -> tuple[str, str, list[tuple[str, str]], list[str], str, tuple[int, int, int]]:
    title = _clean_text(getattr(embed, "title", "") or "لوحة Clan of Brothers")
    author = getattr(embed, "author", None)
    eyebrow = _clean_text(getattr(author, "name", "") or "Clan of Brothers")
    blocks: list[tuple[str, str]] = []
    raw_description = str(getattr(embed, "description", "") or "")
    if raw_description:
        current_heading = ""
        current_lines: list[str] = []

        def flush_description():
            if current_heading or any(line.strip() for line in current_lines):
                blocks.append((current_heading, "\n".join(current_lines).strip()))

        for raw_line in raw_description.splitlines():
            line = _clean_text(raw_line)
            if not line or set(line) <= {"━", "─", "—", "-"}:
                continue
            section = re.match(r"^▌\s*\*\*(.+?)\*\*\s*$", line)
            if section:
                flush_description()
                current_heading = _clean_text(section.group(1))
                current_lines = []
            else:
                current_lines.append(line)
        flush_description()
    for field in getattr(embed, "fields", ()) or ():
        name = _clean_text(getattr(field, "name", "") or "")
        value = _clean_text(getattr(field, "value", "") or "")
        if name or value:
            blocks.append((name, value))
    footer_obj = getattr(embed, "footer", None)
    footer = _clean_text(getattr(footer_obj, "text", "") or "")
    footer = "\n".join(line for line in footer.splitlines() if not _MARKER_RE.match(line.strip()))
    if not footer.strip():
        footer = ""
    buttons: list[str] = []
    for component in getattr(view, "children", ()) or ():
        label = _clean_text(getattr(component, "label", "") or "")
        placeholder = _clean_text(getattr(component, "placeholder", "") or "")
        if label or placeholder:
            buttons.append(label or placeholder)
        for option in getattr(component, "options", ()) or ():
            option_label = _clean_text(getattr(option, "label", "") or "")
            option_description = _clean_text(getattr(option, "description", "") or "")
            if option_label:
                buttons.append(f"{option_label} — {option_description}" if option_description else option_label)
    color = getattr(embed, "color", None)
    value = getattr(color, "value", 0x5865F2) if color else 0x5865F2
    accent = ((value >> 16) & 255, (value >> 8) & 255, value & 255)
    return title, eyebrow, blocks, buttons, footer, accent


def _render_cached(key: str, payload: tuple) -> bytes:
    title, eyebrow, blocks, buttons, footer, accent = payload
    title_font = ImageFont.truetype(str(_BOLD_FONT), 38)
    section_font = ImageFont.truetype(str(_BOLD_FONT), 27)
    body_font = ImageFont.truetype(str(_NORMAL_FONT), 25)
    button_font = ImageFont.truetype(str(_BOLD_FONT), 20)
    eyebrow_font = ImageFont.truetype(str(_BOLD_FONT), 16)
    footer_font = ImageFont.truetype(str(_NORMAL_FONT), 19)

    max_text_width = _WIDTH - 2 * _PAD
    title_lines = _wrap(title, title_font, max_text_width - 150)
    title_lines = title_lines or [title]
    prepared: list[tuple[str, list[str]]] = []
    for heading, text in blocks:
        parts: list[str] = []
        for paragraph in text.splitlines() or [text]:
            paragraph = paragraph.strip()
            if paragraph:
                parts.extend(_wrap(paragraph, body_font, max_text_width - 28))
            else:
                parts.append("")
        prepared.append((heading, parts))
    button_labels = []
    for label in buttons:
        lines = _wrap(label, button_font, max_text_width - 42)
        button_labels.append(" ".join(lines) if lines else label)
    footer_lines = []
    for line in footer.splitlines():
        footer_lines.extend(_wrap(line, footer_font, max_text_width))

    header_height = max(174, 76 + len(title_lines) * 49)
    body_height = 44
    for heading, lines in prepared:
        body_height += (43 if heading else 18) + max(1, len(lines)) * 39 + 25
    button_rows = (len(button_labels) + 2) // 3
    button_height = (button_rows * 54 + 35) if button_rows else 0
    footer_height = len(footer_lines) * 31 + (30 if footer_lines else 0)
    height = max(420, header_height + body_height + button_height + footer_height + 58)

    image = Image.new("RGB", (_WIDTH, height), _BG)
    draw = ImageDraw.Draw(image)
    # Exact, repeatable layout: grid, restrained brand border, one highlighted title.
    for x in range(20, _WIDTH, 40):
        draw.line((x, 0, x, height), fill=(18, 23, 31), width=1)
    for y in range(20, height, 40):
        draw.line((0, y, _WIDTH, y), fill=(18, 23, 31), width=1)
    draw.rounded_rectangle((14, 14, _WIDTH - 14, height - 14), radius=22,
                           outline=(*accent, 220), width=3)
    draw.rounded_rectangle((30, 30, _WIDTH - 30, header_height), radius=17,
                           fill=(17, 22, 31), outline=(44, 53, 68), width=2)
    draw.text((_PAD, 55), eyebrow, font=eyebrow_font, fill=(*accent, 255))
    cursor_y = 92
    for line in title_lines:
        draw.text((_PAD, cursor_y), _display(line), font=title_font, fill=_WHITE)
        cursor_y += 49
    logo = Image.open(_LOGO).convert("RGBA")
    logo.thumbnail((118, 118), Image.Resampling.LANCZOS)
    logo_x = _WIDTH - _PAD - logo.width
    logo_y = 42 + max(0, (header_height - 118) // 5)
    image.paste(logo, (logo_x, logo_y), logo)
    draw = ImageDraw.Draw(image)

    y = header_height + 30
    for heading, lines in prepared:
        if heading:
            section_bg = tuple(max(24, int(channel * 0.22)) for channel in accent)
            draw.rounded_rectangle((_PAD, y, _WIDTH - _PAD, y + 42), radius=8,
                                   fill=section_bg)
            draw.text((_WIDTH - _PAD - 16, y + 6), _display(_without_emoji(heading)),
                      font=section_font, fill=accent, anchor="ra")
            y += 56
        else:
            y += 8
        for line in lines:
            if not line:
                y += 18
                continue
            # Bullet and numbered lines retain hierarchy without relying on emoji fonts.
            clean = line.lstrip("•◆▌- ")
            marker = "•" if clean != line else ""
            rendered = _display(clean if marker else line)
            if marker:
                draw.ellipse((_WIDTH - _PAD - 13, y + 13, _WIDTH - _PAD - 5, y + 21), fill=accent)
            draw.text((_WIDTH - _PAD - (23 if marker else 0), y), rendered,
                      font=body_font, fill=(222, 228, 237), anchor="ra")
            y += 39
        y += 22

    if button_labels:
        draw.text((_WIDTH - _PAD, y), _display("الأزرار المتاحة"), font=section_font,
                  fill=(*accent, 255), anchor="ra")
        y += 48
        for index, label in enumerate(button_labels):
            row, col = divmod(index, 3)
            right = _WIDTH - _PAD - col * 280
            left = right - 258
            top = y + row * 54
            draw.rounded_rectangle((left, top, right, top + 42), radius=12,
                                   fill=(27, 35, 48), outline=(*accent, 210), width=2)
            draw.text((right - 12, top + 8), _display(label), font=button_font,
                      fill=_WHITE, anchor="ra")
        y += button_rows * 54 + 18

    if footer_lines:
        draw.line((_PAD, y, _WIDTH - _PAD, y), fill=(*accent, 160), width=2)
        y += 14
        for line in footer_lines:
            draw.text((_WIDTH - _PAD, y), _display(line), font=footer_font,
                      fill=_MUTED, anchor="ra")
            y += 31

    # Three-frame restrained motion: pulse a small mark on the header rule only;
    # all copy stays perfectly still and legible.
    frames = []
    quantized_base = image.quantize(colors=160, method=Image.Quantize.MEDIANCUT,
                                    dither=Image.Dither.NONE)
    for brightness in (0.62, 1.0, 0.62):
        frame = image.copy()
        fd = ImageDraw.Draw(frame)
        pulse_color = tuple(int(channel * brightness) for channel in accent)
        fd.rounded_rectangle((48, 24, _WIDTH - 48, 28), radius=2,
                             fill=pulse_color)
        frames.append(frame.convert("RGB").quantize(colors=160,
                      method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE))
    out = io.BytesIO()
    frames[0].save(out, format="GIF", save_all=True, append_images=frames[1:],
                    duration=420, loop=0, optimize=True, disposal=2)
    return out.getvalue()


@lru_cache(maxsize=32)
def _render_cached_by_content(key: str, payload: tuple) -> bytes:
    return _render_cached(key, payload)


def render_panel_gif(embed, view=None) -> tuple[bytes, str]:
    """Return a looping branded card containing every user-facing embed/button word."""
    title, eyebrow, blocks, buttons, footer, accent = _extract(embed, view)
    payload = (title, eyebrow, tuple(blocks), tuple(buttons), footer, accent)
    fingerprint = hashlib.sha256(repr(payload).encode("utf-8")).hexdigest()
    data = _render_cached_by_content(fingerprint, payload)
    return data, fingerprint
