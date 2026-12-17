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
    def test_catalog_command_is_owned_by_the_panels_subsystem(self):
        components = bot._panels_subsystem.components
        self.assertIs(bot.text_catalog_cmd, components.text_catalog_cmd)
        self.assertIs(bot._text_catalog_content, components._text_catalog_content)
        self.assertIs(bot._text_catalog_embed, components._text_catalog_embed)
        self.assertIs(bot._get_guide_panel_specs, components._get_guide_panel_specs)

    async def test_every_choice_builds_read_only_preview_in_its_configured_format(self):
        self.assertLessEqual(len(bot._TEXT_CATALOG_CHOICES), 25)
        with (patch.object(bot, "get_cfg", side_effect=AssertionError("DB access")),
              patch.object(bot, "save_cfg", side_effect=AssertionError("DB write")),
              patch.object(bot, "upsert_panel", side_effect=AssertionError("Discord write"))):
            for _name, key in bot._TEXT_CATALOG_CHOICES:
                with self.subTest(key=key):
                    if key == "rules" or key.startswith("sticky_"):
                        self.assertIsInstance(bot._text_catalog_content(key), str)
                        self.assertIsNone(bot._text_catalog_embed(key))
                    else:
                        self.assertIsInstance(bot._text_catalog_embed(key), discord.Embed)

    async def test_command_sends_private_non_ping_preview(self):
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        await bot.text_catalog_cmd.callback(interaction, "gate")
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertFalse(kwargs["allowed_mentions"].everyone)
        self.assertIsInstance(kwargs["embed"], discord.Embed)
        self.assertNotIn("view", kwargs)

    async def test_rules_preview_is_plain_text_and_private(self):
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        await bot.text_catalog_cmd.callback(interaction, "rules")
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertIsInstance(kwargs["content"], str)
        self.assertIn("القوانين", kwargs["content"])
        self.assertNotIn("embed", kwargs)
        self.assertNotIn("view", kwargs)
        self.assertFalse(kwargs["allowed_mentions"].everyone)

    async def test_unknown_key_rejected(self):
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        await bot.text_catalog_cmd.callback(interaction, "missing")
        kwargs = interaction.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertNotIn("embed", kwargs)
