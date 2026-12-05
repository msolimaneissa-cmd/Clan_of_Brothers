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

    def test_bilingual_copy_uses_separate_language_sections_and_a_light_card(self):
        copy = C.bilingual_text("نص عربي", "English text")
        self.assertIn("### 🇪🇬 العربية", copy)
        self.assertIn("### 🇬🇧 ENGLISH", copy)
        self.assertIn("> English text", copy)

        card = C.ansi_box("دليل سريع", ["خطوة أولى", "", "خطوة ثانية"])
        self.assertIn("> **✦", card)
        self.assertIn("> ◈", card)
        self.assertNotIn("\n> ◈ \n", card)

    def test_static_panels_have_consistent_arabic_and_english_hierarchy(self):
        embeds = [
            C.gate_embed(), C.rules_embed(), C.trap_warning_embed(),
            bot.ticket_panel_embed(), bot.shop_panel_embed(), bot.game_hub_panel_embed(),
            bot._commands_guide_embed(), bot._staff_ops_guide_embed(),
            bot._levelup_guide_embed(), bot.invite_hub_panel_embed(),
        ]
        for embed in embeds:
            self.assertIn("🇪🇬 العربية", embed.description)
            self.assertIn("🇬🇧 ENGLISH", embed.description)
            self.assertLessEqual(len(embed.description), 4096)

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


class UpsertPanelCleanupTests(unittest.TestCase):
    BOT_ID = 70000001

    def setUp(self):
        self.guild_id = 90000101
        self.channel_id = 90000102
        bot._db.execute("DELETE FROM guild_cfg WHERE guild_id=?", (self.guild_id,))
        bot._db.commit()
        self.original_bot = bot.bot
        bot.bot = SimpleNamespace(user=SimpleNamespace(id=self.BOT_ID))

    def tearDown(self):
        bot.bot = self.original_bot
        bot._db.execute("DELETE FROM guild_cfg WHERE guild_id=?", (self.guild_id,))
        bot._db.commit()

    def _view(self):
        view = discord.ui.View(timeout=None)
        view.add_item(discord.ui.Button(
            label="Open panel", style=discord.ButtonStyle.primary, custom_id="dedupe_panel_button"))
        return view

    def _message_components(self, view):
        return [SimpleNamespace(children=[_as_message_component(item) for item in view.children])]

    def test_unchanged_panel_run_still_removes_old_bot_copy_but_not_member_message(self):
        view = self._view()
        embed = discord.Embed(title="Current panel")
        canonical = _FakeMessage(
            101, embed, author_id=self.BOT_ID,
            components=self._message_components(view),
        )
        duplicate = _FakeMessage(
            99, discord.Embed(title="Legacy title"), author_id=self.BOT_ID,
            components=self._message_components(view),
        )
        member_copy = _FakeMessage(
            98, discord.Embed(title="Legacy title"), author_id=12345,
            components=self._message_components(view),
        )
        channel = _FakePanelChannel(self.channel_id, [canonical, duplicate, member_copy])
        guild = SimpleNamespace(id=self.guild_id)
        sender = asyncio.run(bot._panel_sender(channel, embed, view))
        bot.save_cfg(self.guild_id, {"panels": {"sample": {
            "ch": channel.id,
            "msg": canonical.id,
            "hash": sender._meta["fingerprint"],
            "img_sha": sender._meta["img_sha"],
        }}})

        cleaned = asyncio.run(bot.upsert_panel(guild, channel, "sample", sender))

        self.assertEqual(cleaned, 1)
        self.assertFalse(sender._last_changed)
        self.assertEqual(channel.sends, [])
        self.assertFalse(canonical.deleted)
        self.assertTrue(duplicate.deleted)
        self.assertFalse(member_copy.deleted)
        self.assertEqual(set(channel.messages), {canonical.id, member_copy.id})

    def test_failed_edit_posts_replacement_then_deletes_tracked_old_copy(self):
        old_message = _FakeMessage(
            101, discord.Embed(title="Pre-redesign title"),
            author_id=self.BOT_ID, fail_edit=True,
        )
        channel = _FakePanelChannel(self.channel_id, [old_message])
        guild = SimpleNamespace(id=self.guild_id)
        view = self._view()
        sender = asyncio.run(bot._panel_sender(
            channel, discord.Embed(title="Refreshed panel"), view))
        bot.save_cfg(self.guild_id, {"panels": {"sample": {
            "ch": channel.id,
            "msg": old_message.id,
            "hash": "stale-fingerprint",
            "img_sha": "",
        }}})

        cleaned = asyncio.run(bot.upsert_panel(guild, channel, "sample", sender))

        self.assertEqual(cleaned, 1)
        self.assertTrue(sender._last_changed)
        self.assertTrue(old_message.deleted)
        self.assertEqual(len(channel.sends), 1)
        saved = bot.get_cfg(self.guild_id)["panels"]["sample"]
        self.assertNotEqual(saved["msg"], old_message.id)
        self.assertEqual(set(channel.messages), {saved["msg"]})

    def test_roles_sync_cleans_duplicates_even_when_all_three_hashes_match(self):
        guild = SimpleNamespace(id=self.guild_id, text_channels=[])
        embeds = bot.roles_panel_embeds()
        for embed in embeds:
            C.bidi_fix_embed(embed)
        views = [bot.NationPanelView(guild), bot.GamesPanelView(guild), bot.StreamerPanelView(guild)]
        for view in views:
            bot._format_outgoing_view(view)
        roles_path = bot.asset_path("roles")
        image_sha = bot._asset_file_sha1(roles_path)
        if roles_path:
            embeds[0].set_image(url="attachment://roles.gif")
        fingerprints = [
            bot._panel_fingerprint(None, embed, view, image_sha if index == 0 else "")
            for index, (embed, view) in enumerate(zip(embeds, views, strict=False))
        ]

        messages = []
        tracked_ids = []
        for index, (embed, view) in enumerate(zip(embeds, views, strict=False)):
            tracked_id = 200 + index
            tracked_ids.append(tracked_id)
            children = [_as_message_component(item) for item in view.children]
            components = [SimpleNamespace(children=children)] if children else []
            messages.append(_FakeMessage(
                tracked_id, embed, author_id=self.BOT_ID, components=components))
            duplicate_children = [_as_message_component(item) for item in view.children]
            messages.append(_FakeMessage(
                100 + index, discord.Embed(title=f"Old roles panel {index}"),
                author_id=self.BOT_ID,
                components=[SimpleNamespace(children=duplicate_children)] if duplicate_children else [],
            ))

        channel = _FakePanelChannel(self.channel_id, messages)
        channel.name = C.CH_ROLES
        guild.text_channels = [channel]
        bot.save_cfg(self.guild_id, {"panels": {"roles_multi": tracked_ids,
                                                   "roles_multi_hashes": fingerprints,
                                                   "roles_img_sha": image_sha}})

        changed, cleaned, errors = asyncio.run(bot._sync_roles_panels(guild))

        self.assertEqual((changed, cleaned, errors), (0, 3, []))
        self.assertEqual(set(channel.messages), set(tracked_ids))


class _FakeMessage:
    def __init__(self, message_id, embed, *, author_id=0, components=None, channel=None, fail_edit=False):
        self.id = message_id
        self.content = ""
        self.embeds = [embed] if embed is not None else []
        self.components = components or []
        self.attachments = []
        self.author = SimpleNamespace(id=author_id)
        self.edits = []
        self.channel = channel
        self.fail_edit = fail_edit
        self.deleted = False

    async def edit(self, *, embed=None, view=None, **kwargs):
        self.edits.append({"embed": embed, "view": view, **kwargs})
        if self.fail_edit:
            raise RuntimeError("simulated edit failure")
        if embed is not None:
            self.embeds = [embed]
        if view is not None:
            bot._format_outgoing_view(view)
            children = [_as_message_component(item) for item in view.children]
            self.components = [SimpleNamespace(children=children)] if children else []
        return self

    async def delete(self, **kwargs):
        self.deleted = True
        if self.channel is not None:
            self.channel.messages.pop(self.id, None)


class _FakeChannel:
    def __init__(self, channel_id, message):
        self.id = channel_id
        self.name = C.CH_CHAT
        self.message = message
        self.messages = {message.id: message}
        message.channel = self
        self.sends = []

    async def fetch_message(self, message_id):
        message = self.messages.get(message_id)
        if message is None:
            raise AssertionError("unexpected or deleted message id")
        return message

    async def history(self, limit=100):
        for message in sorted(self.messages.values(), key=lambda item: item.id, reverse=True)[:limit]:
            yield message

    async def send(self, **kwargs):
        self.sends.append(kwargs)
        raise AssertionError("a full repair must not repost a tracked sticky")


class _FakePanelChannel:
    def __init__(self, channel_id, messages=()):
        self.id = channel_id
        self.name = C.CH_CHAT
        self.messages = {message.id: message for message in messages}
        self.sends = []
        for message in self.messages.values():
            message.channel = self

    async def fetch_message(self, message_id):
        message = self.messages.get(message_id)
        if message is None:
            raise AssertionError("tracked panel message not found")
        return message

    async def history(self, limit=100):
        for message in sorted(self.messages.values(), key=lambda item: item.id, reverse=True)[:limit]:
            yield message

    async def send(self, **kwargs):
        self.sends.append(kwargs)
        message_id = max(self.messages, default=100) + 1
        view = kwargs.get("view")
        children = [_as_message_component(item) for item in getattr(view, "children", ())]
        components = [SimpleNamespace(children=children)] if children else []
        message = _FakeMessage(
            message_id,
            kwargs.get("embed"),
            author_id=70000001,
            components=components,
            channel=self,
        )
        self.messages[message.id] = message
        return message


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

    def test_sticky_refresh_keeps_one_bot_copy_and_never_reposts(self):
        guild_id = 90000011
        channel_id = 90000012
        message_id = 90000013
        bot_id = 70000002
        old_feature_bot = F._bot
        F._bot = SimpleNamespace(user=SimpleNamespace(id=bot_id))

        def _sticky_components():
            view = F.StickyGuideView("chat")
            return [SimpleNamespace(children=[_as_message_component(item) for item in view.children])]

        canonical = _FakeMessage(
            message_id, discord.Embed(description="Old sticky copy"),
            author_id=bot_id, components=_sticky_components(),
        )
        duplicate = _FakeMessage(
            message_id - 1, discord.Embed(description="Older sticky copy"),
            author_id=bot_id, components=_sticky_components(),
        )
        member_message = _FakeMessage(
            message_id - 2, discord.Embed(description="Member message"),
            author_id=12345, components=_sticky_components(),
        )
        channel = _FakeChannel(channel_id, canonical)
        channel.messages[duplicate.id] = duplicate
        channel.messages[member_message.id] = member_message
        duplicate.channel = channel
        member_message.channel = channel
        guild = SimpleNamespace(id=guild_id, text_channels=[channel])
        F._db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
        F._db.execute(
            "INSERT INTO sticky_state(channel_id,guild_id,kind,message_id) VALUES(?,?,?,?)",
            (channel_id, guild_id, "chat", message_id),
        )
        F._db.commit()
        F._STICKY_MSG_IDS.pop(channel_id, None)

        try:
            changed, unchanged, errors = asyncio.run(F.refresh_sticky_guides_diff(guild))
            self.assertEqual((changed, unchanged, errors), (1, 0, []))
            self.assertFalse(canonical.deleted)
            self.assertTrue(duplicate.deleted)
            self.assertFalse(member_message.deleted)
            self.assertEqual(set(channel.messages), {canonical.id, member_message.id})
            self.assertEqual(channel.sends, [])

            changed, unchanged, errors = asyncio.run(F.refresh_sticky_guides_diff(guild))
            self.assertEqual((changed, unchanged, errors), (0, 1, []))
            self.assertEqual(len(canonical.edits), 1)
        finally:
            F._bot = old_feature_bot
            F._db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
            F._db.commit()
            F._STICKY_MSG_IDS.pop(channel_id, None)


if __name__ == "__main__":
    unittest.main()
