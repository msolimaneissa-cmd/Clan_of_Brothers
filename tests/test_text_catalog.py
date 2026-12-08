"""Catalog previews never publish or mutate managed messages."""
import importlib  # Deferred until the synthetic DB path is set.
import atexit
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_dir = tempfile.TemporaryDirectory(prefix="cb-catalog-tests-")
atexit.register(_dir.cleanup)
os.environ["DB_FILE"] = os.path.join(_dir.name, "test.db")

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')


class TextCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_choice_builds_an_embed_without_db_or_discord_changes(self):
        self.assertLessEqual(len(bot._TEXT_CATALOG_CHOICES), 25)
        with (patch.object(bot, "get_cfg", side_effect=AssertionError("DB access")),
              patch.object(bot, "save_cfg", side_effect=AssertionError("DB write")),
              patch.object(bot, "upsert_panel", side_effect=AssertionError("Discord write"))):
            for _name, key in bot._TEXT_CATALOG_CHOICES:
                with self.subTest(key=key):
                    self.assertIsInstance(bot._text_catalog_embed(key), discord.Embed)

    async def test_command_sends_private_non_ping_preview(self):
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        await bot.text_catalog_cmd.callback(interaction, "gate")
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertFalse(kwargs["allowed_mentions"].everyone)
        self.assertIsInstance(kwargs["embed"], discord.Embed)
        self.assertNotIn("view", kwargs)

    async def test_unknown_key_rejected(self):
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        await bot.text_catalog_cmd.callback(interaction, "missing")
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertNotIn("embed", kwargs)
