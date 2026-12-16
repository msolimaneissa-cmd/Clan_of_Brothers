# -*- coding: utf-8 -*-
"""حارس ربط المكوّنات: كل اسم `runtime.X` تستخدمه الـ cogs لازم يكون متاح فعلًا،
وكل أمر مذكور في دليل `/help` لازم يكون أمرًا مسجّلًا في شجرة البوت.
"""
from __future__ import annotations

import ast
import importlib
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _runtime_attrs_used(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    used: set[str] = set()
    assigned: set[str] = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id == "runtime"):
            if isinstance(node.ctx, ast.Load):
                used.add(node.attr)
            else:
                assigned.add(node.attr)
    return used - assigned


def test_every_runtime_attribute_used_by_cogs_is_bound():
    bot = importlib.import_module("bot")
    from cogs import rooms as rooms_module

    runtime = rooms_module._Runtime(vars(bot))
    missing: list[str] = []
    for path in sorted((ROOT / "cogs").glob("*.py")):
        for attr in sorted(_runtime_attrs_used(path)):
            try:
                getattr(runtime, attr)
            except AttributeError:
                missing.append(f"{path.name}:runtime.{attr}")
    assert not missing, f"مكوّنات الـ cogs بتستخدم أسماء غير مربوطة في bot.py: {missing}"


def test_deferred_room_rename_helper_is_exported():
    bot = importlib.import_module("bot")
    assert callable(getattr(bot, "_gr_schedule_deferred_rename", None))


def _all_defined_command_names() -> set[str]:
    """أسماء كل الأوامر المعرّفة في الكود: شجرة bot.py + أوامر الـ Cogs + المجموعات."""
    bot = importlib.import_module("bot")
    names = {cmd.name for cmd in bot.bot.tree.get_commands()}
    for path in [ROOT / "bot.py", *sorted((ROOT / "cogs").glob("*.py"))]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for deco in node.decorator_list:
                if not isinstance(deco, ast.Call):
                    continue
                func = deco.func
                attr = func.attr if isinstance(func, ast.Attribute) else (
                    func.id if isinstance(func, ast.Name) else "")
                if attr not in {"command", "hybrid_command", "context_menu"}:
                    continue
                name = node.name
                for kw in deco.keywords:
                    if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                        name = kw.value.value
                names.add(name)
    return names


def test_help_sections_only_reference_registered_commands():
    import config as C

    names = _all_defined_command_names()
    missing: list[str] = []
    for _key, _title, items in C.HELP_SECTIONS:
        for label, _desc in items:
            for token in str(label).replace("•", " ").split():
                token = token.strip("`")
                if token.startswith("/") and token[1:].split("|")[0] not in names:
                    missing.append(token)
    assert not missing, f"دليل /help بيذكر أوامر غير مسجّلة: {missing}"


@pytest.mark.parametrize("phrase", ["selfupdate"])
def test_removed_self_updater_is_not_advertised(phrase):
    import config as C

    help_text = repr(C.HELP_SECTIONS)
    assert phrase not in help_text
