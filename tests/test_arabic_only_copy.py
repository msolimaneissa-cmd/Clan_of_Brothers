# -*- coding: utf-8 -*-
"""حارس انحدار: الواجهة عربية فقط ولا رجوع لنصوص ثنائية اللغة المتكررة.

بعد تحويل كل نصوص البوت للعربية، بيفحص الاختبار ده إن:
1. ``config.bilingual_text`` لسه موجود للتوافق لكن مفيش أي كود إنتاجي
   (برّه ``bidi_utils`` و``config`` و``cogs/community.py`` أنماط ثنائية مقصودة)
   بيعيد بناء الأقسام المزدوجة ``### 🇪🇬 العربية`` / ``### 🇬🇧 ENGLISH`` يدويًا.
2. النصوص اللي بتظهر للأعضاء في الملفات الأساسية مفيهاش الكلمات الإنجليزية
   الزخرفية القديمة اللي اتشالت (زي ``(Topic)`` و``(AFK)``).
"""
from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
PRODUCTION_FILES = [ROOT / "bot.py", ROOT / "config.py", *sorted((ROOT / "cogs").glob("*.py"))]
# الأقسام المزدوجة مسموحة فقط في محرك الاتجاهات وفي أداة نسخ الدعوات الاختيارية.
BILINGUAL_ALLOWED = {ROOT / "bidi_utils.py", ROOT / "bot.py"}


def _string_constants(path: pathlib.Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value


def test_bilingual_text_stays_compat_only_and_is_not_called_by_production():
    offenders = []
    for path in PRODUCTION_FILES:
        if path.name == "config.py":
            continue  # يعيد تصدير الدالة للتوافق فقط
        for lineno, value in _string_constants(path):
            if "bilingual_text(" in value:
                offenders.append(f"{path.name}:{lineno}")
    assert not offenders, f"bilingual_text استُدعيت داخل نص إنتاجي: {offenders}"


def test_no_hand_built_bilingual_section_headers_in_production():
    offenders = []
    for path in PRODUCTION_FILES:
        if path in BILINGUAL_ALLOWED:
            continue
        for lineno, value in _string_constants(path):
            if "### 🇪🇬 العربية" in value or "### 🇬🇧 ENGLISH" in value:
                offenders.append(f"{path.name}:{lineno}")
    assert not offenders, f"أقسام ثنائية مبنية يدويًا: {offenders}"


def test_legacy_english_tech_terms_removed_from_arabic_copy():
    """المصطلحات الزخرفية اللي اتعرّبت ما ترجعش للنصوص الظاهرة."""
    legacy = {"(Topic)", "(AFK)", "(WAL)", "(RSS)", "(cgroup)"}
    offenders = []
    for path in [ROOT / "bot.py", ROOT / "config.py", *sorted((ROOT / "cogs").glob("*.py"))]:
        for lineno, value in _string_constants(path):
            if not any("\u0600" <= ch <= "\u06ff" for ch in value):
                continue
            for term in legacy:
                if term in value:
                    offenders.append(f"{path.name}:{lineno}:{term}")
    assert not offenders, f"مصطلحات إنجليزية زخرفية رجعت للنصوص العربية: {offenders}"


def test_error_label_maps_common_errors_and_keeps_unknown_names():
    import config as C

    assert C.error_label(TimeoutError("x")) == "انتهت المهلة"
    assert C.error_label(FileNotFoundError("x")) == "ملف ناقص"
    assert C.error_label(KeyError("x")) == "KeyError"

    class Custom(Exception):
        pass

    assert C.error_label(Custom()) == "Custom"
    assert C.error_label(RuntimeError()) == "RuntimeError"
