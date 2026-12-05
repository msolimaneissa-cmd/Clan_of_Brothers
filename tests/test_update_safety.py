"""Regression tests for bidi formatting and message-safe panel/sticky updates."""

import atexit
import asyncio
import inspect
import os
import tempfile
import unittest
import warnings
from types import SimpleNamespace

_TEST_DB_DIR = tempfile.TemporaryDirectory(prefix="cb-update-tests-")
os.environ["DB_FILE"] = os.path.join(_TEST_DB_DIR.name, "test.db")
atexit.register(_TEST_DB_DIR.cleanup)

import discord

import bot
import config as C
import features as F


def _as_message_component(component):
    """Represent a component as discord.py exposes it on a fetched Message."""
    options = [
        SimpleNamespace(
            label=option.label,
            value=option.value,
            description=option.description,
            emoji=option.emoji,
            default=option.default,
        )
        for option in getattr(component, "options", ())
    ]
    return SimpleNamespace(
        type=component.type,
        custom_id=getattr(component, "custom_id", None),
        label=getattr(component, "label", None),
        placeholder=getattr(component, "placeholder", None),
        style=getattr(component, "style", None),
        url=getattr(component, "url", None),
        emoji=getattr(component, "emoji", None),
        disabled=getattr(component, "disabled", False),
        min_values=getattr(component, "min_values", None),
        max_values=getattr(component, "max_values", None),
        channel_types=getattr(component, "channel_types", ()),
        options=options,
    )


class _SampleModal(discord.ui.Modal, title="النموذج | Example Form"):
    name = discord.ui.TextInput(
        label="اكتب اسمك | Enter your name",
        placeholder="اسمك أو لقبك | Name or nickname",
        max_length=50,
    )


class BidiFormattingTests(unittest.TestCase):
    def test_english_segment_precedes_arabic_explanation_and_is_idempotent(self):
        fixed = C.bidi_fix("لا تكتب هنا أبدًا ｜ Do Not Type")
        self.assertLess(fixed.index("Do Not Type"), fixed.index("لا تكتب"))
        self.assertEqual(C.bidi_fix(fixed), fixed)

        styled = C.bidi_fix("القوانين ｜ 𝗥𝗨𝗟𝗘𝗦")
        self.assertLess(styled.index("𝗥𝗨𝗟𝗘𝗦"), styled.index("القوانين"))
        self.assertEqual(C.bidi_fix(styled), styled)

    def test_unsafe_direction_controls_are_removed(self):
        fixed = C.bidi_fix("abc\u202e123")
        self.assertNotIn("\u202e", fixed)
        self.assertEqual(C.bidi_fix(fixed), fixed)

    def test_modal_labels_and_title_are_formatted_within_discord_limits(self):
        modal = _SampleModal()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            bot._format_outgoing_modal(modal)
            self.assertLessEqual(len(modal.title), 45)
            self.assertLessEqual(len(modal.name.label), 45)
            self.assertLessEqual(len(modal.name.placeholder), 100)
            self.assertEqual(C.bidi_fix(modal.title), modal.title)
            self.assertEqual(C.bidi_fix(modal.name.label), modal.name.label)
        self.assertTrue(getattr(discord.InteractionResponse.send_modal, "_cb_bidi_wrapped", False))


class PanelComponentComparisonTests(unittest.TestCase):
    def setUp(self):
        self.view = discord.ui.View(timeout=None)
        self.view.add_item(discord.ui.Button(
            label="Open panel", style=discord.ButtonStyle.primary, custom_id="panel_open"))
        self.view.add_item(discord.ui.Select(
            placeholder="Choose one",
            custom_id="panel_select",
            options=[discord.SelectOption(
                label="First choice", value="first", description="The first option")],
        ))
        bot._format_outgoing_view(self.view)

    def _message(self):
        children = [
            discord.components._component_factory(item.to_component_dict())
            for item in self.view.children
        ]
        return SimpleNamespace(
            content="",
            embeds=[],
            attachments=[],
            components=[SimpleNamespace(children=children)],
        )

    def test_matching_components_match_and_changed_action_does_not(self):
        message = self._message()
        self.assertTrue(bot._message_matches_panel(message, None, None, None, self.view))

        message.components[0].children[0].custom_id = "different_action"
        self.assertFalse(bot._message_matches_panel(message, None, None, None, self.view))

    def test_style_and_option_description_are_part_of_component_fingerprint(self):
        message = self._message()
        message.components[0].children[0].style = discord.ButtonStyle.danger
        self.assertFalse(bot._message_matches_panel(message, None, None, None, self.view))

        message = self._message()
        message.components[0].children[1].options[0].description = "Changed description"
        self.assertFalse(bot._message_matches_panel(message, None, None, None, self.view))

        before = bot._panel_fingerprint(None, None, self.view)
        self.view.children[1].options[0].description = "Updated option help"
        after = bot._panel_fingerprint(None, None, self.view)
        self.assertNotEqual(before, after)


class _FakeMessage:
    def __init__(self, message_id, embed):
        self.id = message_id
        self.content = ""
        self.embeds = [embed]
        self.components = []
        self.edits = []

    async def edit(self, *, embed=None, view=None, **kwargs):
        self.edits.append({"embed": embed, "view": view, **kwargs})
        if embed is not None:
            self.embeds = [embed]
        if view is not None:
            bot._format_outgoing_view(view)
            children = [_as_message_component(item) for item in view.children]
            self.components = [SimpleNamespace(children=children)] if children else []
        return self


class _FakeChannel:
    def __init__(self, channel_id, message):
        self.id = channel_id
        self.name = C.CH_CHAT
        self.message = message
        self.sends = []

    async def fetch_message(self, message_id):
        if message_id != self.message.id:
            raise AssertionError("unexpected sticky message id")
        return self.message

    async def send(self, **kwargs):
        self.sends.append(kwargs)
        raise AssertionError("a full repair must not repost a tracked sticky")


class FullRepairStickySafetyTests(unittest.TestCase):
    def test_full_repair_uses_the_edit_only_sticky_path(self):
        source = inspect.getsource(bot.run_live_update)
        self.assertIn("_refresh_sticky_guides_in_place(guild)", source)
        self.assertNotIn("deploy_all_sticky_guides", source)

    def test_sticky_text_and_view_update_in_place_only_when_changed(self):
        guild_id = 90000001
        channel_id = 90000002
        message_id = 90000003
        old_deploy = F.deploy_all_sticky_guides

        async def forbidden_deploy(*args, **kwargs):
            raise AssertionError("full repair must not deploy/repost sticky guides")

        F.deploy_all_sticky_guides = forbidden_deploy
        message = _FakeMessage(message_id, discord.Embed(description="Old sticky copy"))
        channel = _FakeChannel(channel_id, message)
        guild = SimpleNamespace(id=guild_id, text_channels=[channel])
        F._db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
        F._db.execute(
            "INSERT INTO sticky_state(channel_id,guild_id,kind,message_id) VALUES(?,?,?,?)",
            (channel_id, guild_id, "chat", message_id),
        )
        F._db.commit()
        F._STICKY_MSG_IDS.pop(channel_id, None)

        try:
            changed, errors = asyncio.run(bot._refresh_sticky_guides_in_place(guild))
            self.assertEqual((changed, errors), (1, []))
            self.assertEqual(message.id, message_id)
            self.assertEqual(len(message.edits), 1)
            self.assertEqual(channel.sends, [])

            # An identical second pass preserves the message and its timestamp.
            changed, errors = asyncio.run(bot._refresh_sticky_guides_in_place(guild))
            self.assertEqual((changed, errors), (0, []))
            self.assertEqual(len(message.edits), 1)

            # A component-only change is also repaired in place, then becomes a no-op.
            message.components[0].children[0].label = "Stale button label"
            changed, errors = asyncio.run(bot._refresh_sticky_guides_in_place(guild))
            self.assertEqual((changed, errors), (1, []))
            self.assertEqual(len(message.edits), 2)
            self.assertEqual(channel.sends, [])

            changed, errors = asyncio.run(bot._refresh_sticky_guides_in_place(guild))
            self.assertEqual((changed, errors), (0, []))
            self.assertEqual(len(message.edits), 2)
            self.assertEqual(channel.sends, [])
        finally:
            F.deploy_all_sticky_guides = old_deploy
            F._db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
            F._db.commit()
            F._STICKY_MSG_IDS.pop(channel_id, None)


if __name__ == "__main__":
    unittest.main()
