"""Regression coverage for discord.py message deletion API compatibility."""

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import bot


class _StrictMessage:
    """Message double that mirrors discord.py's delete(*, delay=None) API."""

    def __init__(self):
        self.guild = SimpleNamespace(id=123)
        self.channel = _StrictChannel()
        self.content = "@everyone"
        self.mention_everyone = True
        self.deleted = False

    async def delete(self, *, delay=None):
        self.deleted = True


class _StrictChannel:
    def __init__(self):
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


class MessageDeleteRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_everyone_here_guard_deletes_message_without_reason_keyword(self):
        message = _StrictMessage()
        member = SimpleNamespace(id=456, bot=False, mention="<@456>")

        with patch.object(bot, "_is_exempt", return_value=False), patch.object(
            bot, "staff_level", return_value=0
        ):
            handled = await bot.handle_everyone_here_guard(message, member)

        self.assertTrue(handled)
        self.assertTrue(message.deleted)
        self.assertEqual(len(message.channel.sent), 1)

    def test_message_delete_calls_do_not_pass_unsupported_reason_keyword(self):
        source_path = Path(__file__).resolve().parents[1] / "bot.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        message_receivers = {"message", "after", "om"}
        unsupported_calls = []

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            receiver = node.func.value
            if (
                node.func.attr == "delete"
                and isinstance(receiver, ast.Name)
                and receiver.id in message_receivers
                and any(keyword.arg == "reason" for keyword in node.keywords)
            ):
                unsupported_calls.append(f"line {node.lineno}: {receiver.id}.delete(reason=...)")

        self.assertEqual(unsupported_calls, [])
