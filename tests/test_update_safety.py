"""Regression tests for bidi formatting and message-safe panel/sticky updates."""

import importlib  # Deferred until the synthetic DB path is set.
import asyncio
import atexit
import inspect
import io
import json
import os
import tempfile
import time
from pathlib import Path
import unittest
import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bidi import get_display

_TEST_DB_DIR = tempfile.TemporaryDirectory(prefix="cb-update-tests-")
os.environ["DB_FILE"] = os.path.join(_TEST_DB_DIR.name, "test.db")
atexit.register(_TEST_DB_DIR.cleanup)

discord = importlib.import_module('discord')

bot = importlib.import_module('bot')
bot._db.executescript(Path('migrations/phase15_streamer_effect_intents.sql').read_text(encoding='utf-8'))
C = importlib.import_module('config')
safe_source_fetch = importlib.import_module('safe_source_fetch')

F = bot.F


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
    name = discord.ui.Label(text="اكتب اسمك | Enter your name", component=discord.ui.TextInput(
        placeholder="اسمك أو لقبك | Name or nickname",
        max_length=50,
    ))


class BidiFormattingTests(unittest.TestCase):
    def test_rtl_context_keeps_logical_order_and_places_english_visually_left(self):
        source = "لا تكتب هنا أبدًا ｜ Do Not Type"
        fixed = C.bidi_fix(source)
        self.assertTrue(fixed.startswith(C._RLM))
        self.assertIn(f"{C._LRI}Do Not Type{C._PDI}", fixed)
        self.assertEqual(C._BIDI_CLEAN_RX.sub("", fixed), source)
        visual = get_display(C._BIDI_CLEAN_RX.sub("", fixed), base_dir="R")
        self.assertLess(visual.index("Do Not Type"), visual.index("اًدبأ"))
        self.assertEqual(C.bidi_fix(fixed), fixed)

        styled_source = "القوانين ｜ 𝗥𝗨𝗟𝗘𝗦"
        styled = C.bidi_fix(styled_source)
        self.assertTrue(styled.startswith(C._RLM))
        self.assertIn(f"{C._LRI}𝗥𝗨𝗟𝗘𝗦{C._PDI}", styled)
        self.assertEqual(C._BIDI_CLEAN_RX.sub("", styled), styled_source)
        visual = get_display(C._BIDI_CLEAN_RX.sub("", styled), base_dir="R")
        arabic_visual = get_display("القوانين", base_dir="R")
        self.assertLess(visual.index("𝗥𝗨𝗟𝗘𝗦"), visual.index(arabic_visual))
        self.assertEqual(C.bidi_fix(styled), styled)

        numeric_source = "المستوى 42 | Sam Official #1_sam"
        numeric_visual = get_display(numeric_source, base_dir="R")
        arabic_level_visual = get_display("المستوى", base_dir="R")
        self.assertLess(numeric_visual.index("Sam Official"), numeric_visual.index("42"))
        self.assertLess(numeric_visual.index("#1_sam"), numeric_visual.index(arabic_level_visual))
        for ltr_token in ("/about", "#1_sam", "42"):
            self.assertEqual(get_display(ltr_token, base_dir="L"), ltr_token)

    def test_mixed_identifiers_numbers_mentions_and_emoji_are_ltr_isolated(self):
        source = "🛡️ العربية | /about #1_sam 42 <@12345> 🎮"
        fixed = C.bidi_fix(source)
        self.assertTrue(fixed.startswith(C._RLM))
        for token in ("/about", "#1_sam", "42", "<@12345>"):
            start = fixed.index(token)
            self.assertGreater(fixed.rfind(C._LRI, 0, start), -1, token)
            self.assertGreater(fixed.find(C._PDI, start + len(token)), start, token)
        self.assertIn("|", fixed)
        self.assertIn("🛡️", fixed)
        self.assertIn("🎮", fixed)
        self.assertEqual(C._BIDI_CLEAN_RX.sub("", fixed), source)
        self.assertEqual(C.bidi_fix(fixed), fixed)

        mention_only = C.bidi_fix("<@12345>")
        self.assertTrue(mention_only.startswith(C._LRM))
        self.assertIn(f"{C._LRI}<@12345>{C._PDI}", mention_only)
        self.assertTrue(C.bidi_fix("١٢٣").startswith(C._LRM))

    def test_message_embed_footer_are_direction_safe_and_room_names_are_ascii_slugs(self):
        source = "🎮 العربية | Sam Official #1_sam 42"
        message = C.bidi_fix(source)
        self.assertTrue(message.startswith(C._RLM))
        self.assertIn(f"{C._LRI}Sam Official{C._PDI}", message)
        self.assertIn(f"{C._LRI}#1_sam{C._PDI}", message)

        embed = discord.Embed(title=source, description=source)
        embed.add_field(name="الغرفة | Room #1", value="منشن <@12345> 🎮", inline=False)
        embed.set_footer(text="العربية | Sam Official #1_sam")
        C.bidi_fix_embed(embed)
        self.assertTrue(embed.title.startswith(C._RLM))
        self.assertTrue(embed.description.startswith(C._RLM))
        self.assertTrue(embed.fields[0].name.startswith(C._RLM))
        self.assertTrue(embed.fields[0].value.startswith(C._RLM))
        self.assertTrue(embed.footer.text.startswith(C._RLM))
        self.assertIn(f"{C._LRI}<@12345>{C._PDI}", embed.fields[0].value)
        self.assertIn(f"{C._LRI}#1_sam{C._PDI}", embed.footer.text)

        room_name = bot._gr_channel_name("🎮", "General", "general")
        self.assertLessEqual(len(room_name), 100)
        self.assertEqual(room_name, "🎮・روم General عام")
        # الاسم عربي فقط للرومات العامة — الـ slug اللاتيني يبقى لرومات المالك
        self.assertNotIn("general-general", room_name)
        self.assertIn("عام", room_name)
        self.assertEqual(C._BIDI_CLEAN_RX.sub("", room_name), room_name)

    def test_creator_signature_is_exact_idempotent_and_fits_footer_limit(self):
        signature = "صنع بـ ❤️ من Sam Official • #1_sam"
        footer = C.append_creator_signature("تذييل | Footer")
        visible = C._BIDI_CLEAN_RX.sub("", footer)
        self.assertEqual(visible, f"تذييل | Footer\n{signature}")
        self.assertTrue(footer.startswith(C._RLM))
        self.assertIn(f"{C._LRI}Sam Official{C._PDI}", footer)
        self.assertIn(f"{C._LRI}#1_sam{C._PDI}", footer)
        self.assertEqual(C.append_creator_signature(footer), footer)
        self.assertLessEqual(len(footer), 2048)

        long_footer = C.append_creator_signature("ع" * 2500)
        self.assertLessEqual(len(long_footer), 2048)
        self.assertTrue(C._BIDI_CLEAN_RX.sub("", long_footer).endswith(signature))

        # Re-fitting an already signed but oversized footer must keep the exact
        # signature as the suffix instead of truncating it with the old prefix.
        signed_source = f"{'ع' * 2500}\n{signature}"
        refitted = C.append_creator_signature(signed_source)
        visible_refitted = C._BIDI_CLEAN_RX.sub("", refitted)
        self.assertLessEqual(len(refitted), 2048)
        self.assertTrue(visible_refitted.endswith(signature))
        self.assertEqual(visible_refitted.count(signature), 1)
        self.assertEqual(C.append_creator_signature(refitted), refitted)

        showcase = C.format_discord_showcase("Title", "Body", footer="Editor")
        self.assertTrue(C._BIDI_CLEAN_RX.sub("", showcase.footer.text).endswith(signature))
        self.assertLessEqual(len(showcase.footer.text), 2048)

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
            C.gate_embed(), C.trap_warning_embed(),
            bot.ticket_panel_embed(), bot.shop_panel_embed(), bot.game_hub_panel_embed(),
            bot.hangout_hub_panel_embed(),
            bot._commands_guide_embed(), bot._staff_ops_guide_embed(),
            bot._levelup_guide_embed(), bot.invite_hub_panel_embed(),
        ]
        for embed in embeds:
            self.assertIn("\n", embed.description)
            self.assertNotIn("🇪🇬 العربية", embed.description)
            self.assertNotIn("🇬🇧 ENGLISH", embed.description)
            self.assertLessEqual(len(embed.description), 4096)

        rules = C.rules_text()
        self.assertIn("# 📜 قوانين السيرفر", C._BIDI_CLEAN_RX.sub("", rules))
        self.assertLessEqual(len(rules), 2000)

    def test_invite_hub_and_personal_cards_use_short_separated_sections(self):
        hub = bot.invite_hub_panel_embed()
        self.assertLess(len(hub.description), 700)
        self.assertEqual(len(hub.fields), 2)
        reward_text = C._BIDI_CLEAN_RX.sub("", hub.fields[0].value)
        self.assertIn("5 دعوات", reward_text)
        self.assertIn("15 دعوة", reward_text)
        self.assertIn("30 دعوة", reward_text)
        self.assertIn("إعادة الانضمام", hub.fields[1].value)
        self.assertTrue(all(not field.inline for field in hub.fields))

        member = SimpleNamespace(display_name="Brother", mention="<@12345>")
        card = bot._invite_card_embed(member, {
            "code": "abc123",
            "real_joins": 5,
            "total_joins": 6,
            "left_joins": 1,
            "fake_joins": 0,
        }, "member")
        self.assertNotIn("🇪🇬 العربية", card.description)
        self.assertNotIn("🇬🇧 ENGLISH", card.description)
        self.assertEqual(len(card.fields), 3)
        self.assertTrue(all(not field.inline for field in card.fields))
        self.assertIn("discord.gg/abc123", card.fields[0].value)
        self.assertIn("https://discord.gg/abc123", card.fields[0].value)

    def test_modal_labels_and_title_are_formatted_within_discord_limits(self):
        modal = _SampleModal()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            bot._format_outgoing_modal(modal)
            self.assertLessEqual(len(modal.title), 45)
            self.assertLessEqual(len(modal.name.text), 45)
            self.assertLessEqual(len(modal.name.component.placeholder), 100)
            self.assertEqual(C.bidi_fix(modal.title), modal.title)
            self.assertEqual(C.bidi_fix(modal.name.text), modal.name.text)
        self.assertTrue(getattr(discord.InteractionResponse.send_modal, "_cb_bidi_wrapped", False))


class AboutAndPresenceTests(unittest.TestCase):
    def test_about_command_is_registered_private_and_signed(self):
        command = bot.bot.tree.get_command("about")
        self.assertIs(command, bot.about_cmd)
        self.assertEqual(command.callback.__module__, "cogs.community")
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        asyncio.run(command.callback(interaction))
        interaction.response.send_message.assert_awaited_once()
        sent = interaction.response.send_message.await_args.kwargs
        self.assertTrue(sent["ephemeral"])
        self.assertIsInstance(sent["embed"], discord.Embed)
        self.assertIn("/help", sent["embed"].description)
        self.assertTrue(C._BIDI_CLEAN_RX.sub("", sent["embed"].footer.text)
                        .endswith(C.CREATOR_SIGNATURE))
        self.assertEqual(sent["allowed_mentions"].to_dict(),
                         discord.AllowedMentions.none().to_dict())

    def test_presence_alert_refresh_is_background_coalesced_and_non_blocking(self):
        async def exercise():
            started, release = asyncio.Event(), asyncio.Event()
            seen = []

            async def slow_apply(*, prefer_kind=None):
                seen.append(prefer_kind)
                if len(seen) == 1:
                    started.set()
                    await release.wait()

            fake_bot = SimpleNamespace(is_ready=lambda: True, guilds=[])
            with (patch.object(bot, "bot", fake_bot),
                  patch.object(bot, "_PRESENCE_ALERTS", {}),
                  patch.object(bot, "_PRESENCE_UPDATE_TASK", None),
                  patch.object(bot, "_PRESENCE_PENDING_KIND", None),
                  patch.object(bot, "_apply_smart_presence", new=slow_apply)):
                bot.push_presence_alert("live", "بث تجريبي")
                task = bot._PRESENCE_UPDATE_TASK
                self.assertIsNotNone(task)
                self.assertFalse(started.is_set())
                await started.wait()
                bot.push_presence_alert("join", "عضو تجريبي")
                bot.push_presence_alert("mvp", "نجم تجريبي")
                release.set()
                await task
                self.assertEqual(seen, ["live", "mvp"])
                self.assertIsNone(bot._PRESENCE_UPDATE_TASK)

        asyncio.run(exercise())

    def test_dynamic_presence_uses_cached_counts_and_rotates_about_slide(self):
        async def exercise():
            guild = SimpleNamespace(
                id=321, member_count=17, members=[],
                voice_channels=[SimpleNamespace(members=[object(), object()])],
            )
            fake_bot = SimpleNamespace(
                is_ready=lambda: True, guilds=[guild], change_presence=AsyncMock())
            with (patch.object(bot, "bot", fake_bot),
                  patch.object(bot, "_PRESENCE_ALERTS", {}),
                  patch.object(bot, "_PRESENCE_TICK", 0),
                  patch.object(C, "ALLOWED_GUILD_IDS", {guild.id})):
                await bot._apply_smart_presence()
                await bot._apply_smart_presence()
                await bot._apply_smart_presence()
            activities = [call.kwargs["activity"].name
                          for call in fake_bot.change_presence.await_args_list]
            self.assertIn("17 عضو", C._BIDI_CLEAN_RX.sub("", activities[0]))
            self.assertIn("2", C._BIDI_CLEAN_RX.sub("", activities[1]))
            self.assertIn("/about", C._BIDI_CLEAN_RX.sub("", activities[2]))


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

    def test_unchanged_panel_leaves_duplicates_and_member_messages_untouched(self):
        view = self._view()
        bot._format_outgoing_view(view)
        embed = discord.Embed(title="Current panel")
        C.bidi_fix_embed(embed)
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

        self.assertEqual(cleaned, 0)
        self.assertFalse(sender._last_changed)
        self.assertEqual(channel.sends, [])
        self.assertFalse(canonical.deleted)
        self.assertFalse(duplicate.deleted)
        self.assertFalse(member_copy.deleted)
        self.assertEqual(set(channel.messages), {canonical.id, duplicate.id, member_copy.id})

    def test_panel_cleanup_does_not_delete_untitled_bot_messages(self):
        unrelated_bot_message = _FakeMessage(
            97, None, author_id=self.BOT_ID,
        )
        short_title_message = _FakeMessage(
            96, discord.Embed(title="x"), author_id=self.BOT_ID,
        )
        channel = _FakePanelChannel(
            self.channel_id, [unrelated_bot_message, short_title_message],
        )

        cleaned = asyncio.run(bot._purge_stale_bot_panels(
            channel, match_titles=["Current panel title"],
        ))

        self.assertEqual(cleaned, 0)
        self.assertFalse(unrelated_bot_message.deleted)
        self.assertFalse(short_title_message.deleted)
        self.assertEqual(set(channel.messages), {unrelated_bot_message.id, short_title_message.id})

    def test_matching_saved_hash_still_checks_the_actual_previous_message(self):
        old_message = _FakeMessage(
            98, discord.Embed(title="Manual change to the old panel"),
            author_id=self.BOT_ID,
        )
        channel = _FakePanelChannel(self.channel_id, [old_message])
        guild = SimpleNamespace(id=self.guild_id)
        sender = asyncio.run(bot._panel_sender(
            channel, discord.Embed(title="Current panel"), self._view()))
        bot.save_cfg(self.guild_id, {"panels": {"sample": {
            "ch": channel.id,
            "msg": old_message.id,
            "hash": sender._meta["fingerprint"],
            "img_sha": sender._meta["img_sha"],
        }}})

        asyncio.run(bot.upsert_panel(guild, channel, "sample", sender))

        self.assertFalse(old_message.deleted)
        self.assertEqual(len(old_message.edits), 1)
        self.assertEqual(len(channel.sends), 0)
        replacement_title = channel.messages[
            bot.get_cfg(self.guild_id)["panels"]["sample"]["msg"]
        ].embeds[0].title
        self.assertEqual(C._BIDI_CLEAN_RX.sub("", replacement_title), "Current panel")

    def test_member_message_in_tracked_config_is_never_edited_or_deleted(self):
        member_message = _FakeMessage(
            99, discord.Embed(title="Member-owned message"), author_id=12345,
        )
        channel = _FakePanelChannel(self.channel_id, [member_message])
        guild = SimpleNamespace(id=self.guild_id)
        sender = asyncio.run(bot._panel_sender(
            channel, discord.Embed(title="Current panel"), self._view()))
        bot.save_cfg(self.guild_id, {"panels": {"sample": {
            "ch": channel.id,
            "msg": member_message.id,
            "hash": "stale-fingerprint",
            "img_sha": "",
        }}})

        with self.assertRaises(RuntimeError):
            asyncio.run(bot.upsert_panel(guild, channel, "sample", sender))

        self.assertFalse(member_message.edits)
        self.assertFalse(member_message.deleted)
        self.assertEqual(len(channel.sends), 0)
        saved = bot.get_cfg(self.guild_id)["panels"]["sample"]
        self.assertEqual(saved["msg"], member_message.id)

    def test_fetch_error_does_not_blindly_send_a_duplicate_panel(self):
        class FetchFailChannel(_FakePanelChannel):
            async def fetch_message(self, message_id):
                raise RuntimeError("temporary API read failure")

        channel = FetchFailChannel(self.channel_id, [])
        guild = SimpleNamespace(id=self.guild_id)
        sender = asyncio.run(bot._panel_sender(
            channel, discord.Embed(title="Current panel"), self._view()))
        bot.save_cfg(self.guild_id, {"panels": {"sample": {
            "ch": channel.id,
            "msg": 101,
            "hash": "stale-fingerprint",
            "img_sha": "",
        }}})

        with self.assertRaisesRegex(RuntimeError, "لم يُنشر بديل"):
            asyncio.run(bot.upsert_panel(guild, channel, "sample", sender))
        self.assertEqual(channel.sends, [])

    def test_failed_edit_preserves_the_old_panel_for_retry(self):
        old_message = _FakeMessage(
            101, discord.Embed(title="Old panel"), author_id=self.BOT_ID,
        )
        channel = _FakePanelChannel(self.channel_id, [old_message])
        old_message.fail_edit = True
        guild = SimpleNamespace(id=self.guild_id)
        sender = asyncio.run(bot._panel_sender(
            channel, discord.Embed(title="Refreshed panel"), self._view()))
        bot.save_cfg(self.guild_id, {"panels": {"sample": {
            "ch": channel.id,
            "msg": old_message.id,
            "hash": "stale-fingerprint",
            "img_sha": "",
        }}})

        with self.assertRaisesRegex(RuntimeError, "فشل تعديل اللوحة"):
            asyncio.run(bot.upsert_panel(guild, channel, "sample", sender))
        self.assertFalse(old_message.deleted)
        self.assertIn(old_message.id, channel.messages)
        self.assertEqual(len(channel.sends), 0)

    def test_pinned_panel_edit_preserves_pin_and_id(self):
        old_message = _FakeMessage(
            100, discord.Embed(title="Old pinned panel"), author_id=self.BOT_ID,
        )
        old_message.pinned = True
        channel = _FakePanelChannel(self.channel_id, [old_message])
        guild = SimpleNamespace(id=self.guild_id)
        sender = asyncio.run(bot._panel_sender(
            channel, discord.Embed(title="New pinned panel"), self._view()))
        bot.save_cfg(self.guild_id, {"panels": {"sample": {
            "ch": channel.id, "msg": old_message.id,
            "hash": "old-hash", "img_sha": "",
        }}})

        asyncio.run(bot.upsert_panel(guild, channel, "sample", sender))

        new_id = bot.get_cfg(self.guild_id)["panels"]["sample"]["msg"]
        self.assertEqual(new_id, old_message.id)
        self.assertTrue(channel.messages[new_id].pinned)
        self.assertFalse(old_message.deleted)
        self.assertEqual(len(old_message.edits), 1)

    def test_pinned_panel_edit_failure_keeps_old_panel(self):
        old_message = _FakeMessage(
            100, discord.Embed(title="Old pinned panel"), author_id=self.BOT_ID,
        )
        old_message.pinned = True
        channel = _FakePanelChannel(self.channel_id, [old_message])
        old_message.fail_edit = True
        guild = SimpleNamespace(id=self.guild_id)
        sender = asyncio.run(bot._panel_sender(
            channel, discord.Embed(title="New pinned panel"), self._view()))
        bot.save_cfg(self.guild_id, {"panels": {"sample": {
            "ch": channel.id, "msg": old_message.id,
            "hash": "old-hash", "img_sha": "",
        }}})

        with self.assertRaisesRegex(RuntimeError, "فشل تعديل اللوحة"):
            asyncio.run(bot.upsert_panel(guild, channel, "sample", sender))

        self.assertFalse(old_message.deleted)
        self.assertTrue(old_message.pinned)
        self.assertEqual(set(channel.messages), {old_message.id})

    def test_text_panel_migrates_legacy_embed_in_place_then_becomes_noop(self):
        legacy_embed = discord.Embed(title="📜 قوانين السيرفر")
        old_message = _FakeMessage(
            101, legacy_embed, author_id=self.BOT_ID,
        )
        old_message.attachments = [SimpleNamespace(filename="rules.gif")]
        channel = _FakePanelChannel(self.channel_id, [old_message])
        guild = SimpleNamespace(id=self.guild_id)
        view = bot.RulesAckView()
        sender = asyncio.run(bot._panel_sender(
            channel, C.rules_text(), view, panel_key="rules"))
        bot.save_cfg(self.guild_id, {"panels": {"rules": {
            "ch": channel.id, "msg": old_message.id,
            "hash": "legacy-fingerprint", "img_sha": "legacy-image",
        }}})

        asyncio.run(bot.upsert_panel(guild, channel, "rules", sender))

        self.assertEqual(old_message.id, 101)
        self.assertEqual(len(old_message.edits), 1)
        self.assertEqual(old_message.content, C.rules_text())
        self.assertEqual(old_message.embeds, [])
        self.assertEqual(old_message.attachments, [])
        self.assertEqual(channel.sends, [])
        current_hash = bot.get_cfg(self.guild_id)["panels"]["rules"]["hash"]
        self.assertEqual(current_hash, sender._meta["fingerprint"])

        asyncio.run(bot.upsert_panel(guild, channel, "rules", sender))
        self.assertEqual(len(old_message.edits), 1)
        self.assertEqual(channel.sends, [])

    def test_text_only_panel_with_stale_attachment_is_not_considered_current(self):
        channel = _FakePanelChannel(self.channel_id, [])
        guild = SimpleNamespace(id=self.guild_id)
        view = bot.RulesAckView()
        sender = asyncio.run(bot._panel_sender(
            channel, C.rules_text(), view, panel_key="rules"))
        message = _FakeMessage(
            102, None, author_id=self.BOT_ID,
            components=[SimpleNamespace(children=[_as_message_component(item) for item in view.children])],
            channel=channel,
        )
        message.content = sender._meta["content"]
        message.attachments = [SimpleNamespace(filename="obsolete.gif")]
        channel.messages[message.id] = message
        bot.save_cfg(self.guild_id, {"panels": {"rules": {
            "ch": channel.id, "msg": message.id,
            "hash": sender._meta["fingerprint"], "img_sha": "",
        }}})

        asyncio.run(bot.upsert_panel(guild, channel, "rules", sender))

        self.assertEqual(len(message.edits), 1)
        self.assertEqual(message.attachments, [])
        self.assertEqual(message.embeds, [])
        self.assertEqual(channel.sends, [])

    def test_changed_panel_is_edited_without_replacement(self):
        old_message = _FakeMessage(
            101, discord.Embed(title="Pre-redesign title"),
            author_id=self.BOT_ID,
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

        self.assertEqual(cleaned, 0)
        self.assertTrue(sender._last_changed)
        self.assertEqual(len(old_message.edits), 1)
        self.assertFalse(old_message.deleted)
        self.assertEqual(len(channel.sends), 0)
        saved = bot.get_cfg(self.guild_id)["panels"]["sample"]
        self.assertEqual(saved["msg"], old_message.id)
        self.assertEqual(set(channel.messages), {saved["msg"]})

    def test_tracked_panel_in_another_channel_does_not_spawn_duplicate(self):
        channel = _FakePanelChannel(self.channel_id, [])
        guild = SimpleNamespace(id=self.guild_id)
        sender = asyncio.run(bot._panel_sender(channel, discord.Embed(title="Panel"), self._view()))
        bot.save_cfg(self.guild_id, {"panels": {"sample": {
            "ch": self.channel_id + 1, "msg": 102, "hash": "", "img_sha": ""}}})
        with self.assertRaisesRegex(RuntimeError, "غير متاحة"):
            asyncio.run(bot.upsert_panel(guild, channel, "sample", sender))
        self.assertEqual(channel.sends, [])

    def test_concurrent_upserts_make_only_one_message(self):
        async def exercise():
            guild = SimpleNamespace(id=self.guild_id)
            channel = _FakePanelChannel(self.channel_id, [])
            bot.save_cfg(self.guild_id, {"panels": {}})
            first = await bot._panel_sender(channel, discord.Embed(title="Panel"), self._view())
            second = await bot._panel_sender(channel, discord.Embed(title="Panel"), self._view())
            entered, release = asyncio.Event(), asyncio.Event()
            original_send = channel.send

            async def delayed_send(**kwargs):
                entered.set()
                await release.wait()
                return await original_send(**kwargs)

            channel.send = delayed_send
            one = asyncio.create_task(bot.upsert_panel(guild, channel, "sample", first, allow_create=True))
            await entered.wait()
            two = asyncio.create_task(bot.upsert_panel(guild, channel, "sample", second, allow_create=True))
            await asyncio.sleep(0)
            self.assertFalse(two.done())
            release.set()
            await asyncio.gather(one, two)
            self.assertEqual(len(channel.sends), 1)
            self.assertEqual(len(channel.messages), 1)
        asyncio.run(exercise())

    def test_roles_sync_does_not_delete_duplicates_when_all_hashes_match(self):
        guild = SimpleNamespace(id=self.guild_id, text_channels=[])
        embeds = bot.roles_panel_embeds()
        for key, embed in zip(("roles_countries", "roles_ranks", "roles_alerts"), embeds, strict=True):
            C.bidi_fix_embed(embed)
            bot._mark_panel_embed(embed, key)
            C.bidi_fix_embed(embed)
        views = [bot.NationPanelView(guild), bot.GamesPanelView(guild), bot.StreamerPanelView(guild)]
        for view in views:
            bot._format_outgoing_view(view)
        roles_path = bot.asset_path("roles")
        role_gifs, image_shas = [], []
        if roles_path:
            for embed, view in zip(embeds, views, strict=False):
                embed.set_image(url="attachment://roles.gif")
                gif, sha = bot.panel_image.render_panel_gif(embed, view)
                role_gifs.append(gif)
                image_shas.append(sha)
        fingerprints = [
            bot._panel_fingerprint(None, embed, view, image_shas[index] if roles_path else "")
            for index, (embed, view) in enumerate(zip(embeds, views, strict=False))
        ]

        messages = []
        tracked_ids = []
        for index, (embed, view) in enumerate(zip(embeds, views, strict=False)):
            tracked_id = 200 + index
            tracked_ids.append(tracked_id)
            children = [_as_message_component(item) for item in view.children]
            components = [SimpleNamespace(children=children)] if children else []
            tracked_message = _FakeMessage(
                tracked_id, embed, author_id=self.BOT_ID, components=components)
            if roles_path:
                tracked_message.attachments = [SimpleNamespace(filename="roles.gif")]
            messages.append(tracked_message)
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
                                                   "roles_img_sha": image_shas[0] if image_shas else "",
                                                   "roles_multi_img_shas": image_shas}})

        changed, cleaned, errors = asyncio.run(bot._sync_roles_panels(guild))

        self.assertEqual((changed, cleaned, errors), (0, 0, []))
        self.assertEqual(len(channel.messages), 6)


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
        self.pinned = False
        self.fail_pin = False

    async def pin(self, **kwargs):
        if self.fail_pin:
            raise RuntimeError("simulated pin failure")
        self.pinned = True

    async def edit(self, *, embed=discord.utils.MISSING, embeds=None, view=None, **kwargs):
        self.edits.append({"embed": embed, "embeds": embeds, "view": view, **kwargs})
        if self.fail_edit:
            raise RuntimeError("simulated edit failure")
        if "content" in kwargs:
            self.content = kwargs["content"] or ""
        if embeds is not None:
            self.embeds = list(embeds)
        elif embed is not discord.utils.MISSING:
            self.embeds = [embed] if embed is not None else []
        if "attachments" in kwargs:
            self.attachments = [
                SimpleNamespace(filename=getattr(item, "filename", ""))
                for item in kwargs["attachments"]
            ]
        if view is not None:
            bot._format_outgoing_view(view)
            children = [_as_message_component(item) for item in view.children]
            self.components = [SimpleNamespace(children=children)] if children else []
        return self

    async def delete(self, *, delay=None):
        self.deleted = True
        if self.channel is not None:
            self.channel.messages.pop(self.id, None)


class _FakeChannel:
    def __init__(self, channel_id, message):
        self.id = channel_id
        self.name = C.CH_CHAT
        self.message = message
        self.messages = {message.id: message}
        self.last_message_id = message.id
        message.channel = self
        self.sends = []
        self.fail_send = False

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
        if self.fail_send:
            raise RuntimeError("simulated sticky send failure")
        message_id = max(self.messages, default=100) + 1
        view = kwargs.get("view")
        children = [_as_message_component(item) for item in getattr(view, "children", ())]
        components = [SimpleNamespace(children=children)] if children else []
        own_id = getattr(getattr(getattr(F, "_bot", None), "user", None), "id", 70000002)
        message = _FakeMessage(
            message_id, kwargs.get("embed"), author_id=own_id,
            components=components, channel=self,
        )
        message.content = kwargs.get("content", "") or ""
        self.messages[message.id] = message
        self.last_message_id = message.id
        return message


class _FakePanelChannel:
    def __init__(self, channel_id, messages=()):
        self.id = channel_id
        self.name = C.CH_CHAT
        self.messages = {message.id: message for message in messages}
        self.sends = []
        self.fail_send = False
        self.fail_pin = False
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
        if self.fail_send:
            raise RuntimeError("simulated send failure")
        message_id = max(self.messages, default=100) + 1
        view = kwargs.get("view")
        children = [_as_message_component(item) for item in getattr(view, "children", ())]
        components = [SimpleNamespace(children=children)] if children else []
        message = _FakeMessage(
            message_id,
            kwargs.get("embed"),
            author_id=getattr(getattr(getattr(bot, "bot", None), "user", None), "id", 70000001),
            components=components,
            channel=self,
        )
        message.fail_pin = self.fail_pin
        sent_file = kwargs.get("file")
        if sent_file is not None:
            message.attachments = [SimpleNamespace(filename=sent_file.filename)]
            sent_file.close()
        self.messages[message.id] = message
        return message


class PersonalInviteCardPrivacyTests(unittest.TestCase):
    BOT_ID = 70000031

    def setUp(self):
        self.guild_id = 90000271
        self.member_id = 90000272
        self.channel_id = 90000273
        bot._db.execute("DELETE FROM personal_invites WHERE guild_id=?", (self.guild_id,))
        bot._db.commit()
        self.original_bot = bot.bot
        self.original_tier_fn = bot._invite_tier_for_member
        self.original_card_fn = bot.make_invite_card
        self.original_timed_invite_fn = bot._create_timed_personal_invite
        bot.bot = SimpleNamespace(user=SimpleNamespace(id=self.BOT_ID))
        bot._invite_tier_for_member = lambda _guild, _member: "member"

        async def make_card(*_args, **_kwargs):
            return io.BytesIO(b"test invite card")

        bot.make_invite_card = make_card
        self.channel = _FakePanelChannel(self.channel_id)
        self.channel.name = C.CH_INVITES
        self.member = SimpleNamespace(
            id=self.member_id, display_name="Brother", mention=f"<@{self.member_id}>",
        )
        self.guild = SimpleNamespace(id=self.guild_id, text_channels=[self.channel])

    def tearDown(self):
        bot.bot = self.original_bot
        bot._invite_tier_for_member = self.original_tier_fn
        bot.make_invite_card = self.original_card_fn
        bot._create_timed_personal_invite = self.original_timed_invite_fn
        bot._db.execute("DELETE FROM personal_invites WHERE guild_id=?", (self.guild_id,))
        bot._db.commit()

    def _row(self, *, user_id=None, message_id=0, channel_id=0):
        return {
            "guild_id": self.guild_id,
            "user_id": user_id or self.member_id,
            "code": "invite123",
            "tier": "member",
            "real_joins": 5,
            "total_joins": 6,
            "left_joins": 1,
            "fake_joins": 0,
            "message_id": message_id,
            "channel_id": channel_id,
        }

    def test_card_image_and_full_link_are_sent_ephemerally_not_to_invite_channel(self):
        sent = {}

        class Followup:
            async def send(_self, **kwargs):
                sent.update(kwargs)

        interaction = SimpleNamespace(
            guild=self.guild, user=self.member, followup=Followup(),
        )
        asyncio.run(bot._send_private_invite_card(
            interaction, self._row(), header_note="Private to you"))

        self.assertEqual(self.channel.sends, [])
        self.assertTrue(sent["ephemeral"])
        self.assertIn("https://discord.gg/invite123", sent["content"])
        self.assertEqual(sent["embed"].image.url, f"attachment://my_invite_{self.member_id}.png")
        self.assertEqual(sent["file"].filename, f"my_invite_{self.member_id}.png")
        self.assertIn("inv_copy_link", {item.custom_id for item in sent["view"].children})
        sent["file"].close()

    def test_switching_duration_updates_the_copy_link_embed_and_ranked_image_together(self):
        async def create_timed(_guild, _member, duration_key):
            self.assertEqual(duration_key, "24h")
            return "timed456", None

        bot._create_timed_personal_invite = create_timed
        view = bot.InviteShareToolsView(
            self.member_id, "invite123", "member",
            invite_stats=self._row(),
        )
        edits = {}

        class Response:
            async def defer(_self, **kwargs):
                edits["deferred"] = kwargs

        async def edit_original_response(**kwargs):
            edits.update(kwargs)

        interaction = SimpleNamespace(
            guild=self.guild, user=self.member, response=Response(),
            edit_original_response=edit_original_response,
        )
        asyncio.run(view.switch_duration(interaction, "24h"))

        self.assertIn("https://discord.gg/timed456", edits["content"])
        duration_value = C._BIDI_CLEAN_RX.sub("", edits["embed"].fields[0].value)
        self.assertIn("24 ساعة", duration_value)
        self.assertEqual(edits["embed"].image.url, f"attachment://my_invite_{self.member_id}.png")
        self.assertEqual(len(edits["attachments"]), 1)
        self.assertEqual(edits["view"].code, "timed456")
        self.assertEqual(edits["view"].duration_key, "24h")
        edits["attachments"][0].close()

    def test_share_text_ends_with_clean_copyable_full_url(self):
        text = bot._invite_share_text(self.member, "invite123", "member", lang="ar")
        self.assertTrue(text.endswith("https://discord.gg/invite123"))
        self.assertNotIn(C._LRM + "https://discord.gg/invite123", text)

    def test_copy_link_button_shows_only_to_its_owner_in_an_ephemeral_code_block(self):
        view = bot.InviteShareToolsView(self.member_id, "invite123", "member")
        button = next(item for item in view.children if item.custom_id == "inv_copy_link")
        responses = []

        class Response:
            async def send_message(_self, *args, **kwargs):
                responses.append((args, kwargs))

        owner = SimpleNamespace(
            user=SimpleNamespace(id=self.member_id), response=Response(),
        )
        asyncio.run(button.callback(owner))
        self.assertTrue(responses[-1][1]["ephemeral"])
        self.assertIn("```https://discord.gg/invite123```", responses[-1][0][0])

        outsider = SimpleNamespace(
            user=SimpleNamespace(id=self.member_id + 1), response=Response(),
        )
        asyncio.run(button.callback(outsider))
        self.assertTrue(responses[-1][1]["ephemeral"])
        self.assertIn("خاص بصاحب البطاقة فقط", responses[-1][0][0])

    def test_member_join_log_does_not_disclose_the_inviter(self):
        source = inspect.getsource(bot.on_member_join)
        self.assertIn("await _track_invite(member)", source)
        self.assertNotIn("inviter_known", source)
        self.assertNotIn("الداعي:", source)

    def test_invites_command_has_no_parameter_for_looking_up_another_member(self):
        responses = []

        class Response:
            async def send_message(_self, *args, **kwargs):
                responses.append((args, kwargs))

        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=self.guild_id),
            user=self.member,
            response=Response(),
        )
        callback = getattr(bot.invites_cmd, "callback", bot.invites_cmd)
        self.assertEqual(tuple(inspect.signature(callback).parameters), ("interaction",))
        asyncio.run(callback(interaction))

        self.assertTrue(responses[0][1]["ephemeral"])

    def test_invites_command_defers_and_sends_existing_card_privately(self):
        bot._db.execute(
            "INSERT INTO personal_invites(guild_id,user_id,code,tier,total_joins,real_joins,"
            "left_joins,fake_joins) VALUES(?,?,?,?,?,?,?,?)",
            (self.guild_id, self.member_id, "invite123", "member", 6, 5, 1, 0),
        )
        bot._db.commit()
        state = {}

        class Response:
            async def defer(_self, **kwargs):
                state["defer"] = kwargs

        class Followup:
            async def send(_self, **kwargs):
                state["send"] = kwargs

        class FakeMember:
            id = self.member_id
            display_name = "Brother"
            mention = f"<@{self.member_id}>"

        FakeMember.display_avatar = SimpleNamespace(url="https://example.invalid/avatar.png")
        interaction = SimpleNamespace(
            guild=self.guild,
            user=FakeMember(),
            response=Response(),
            followup=Followup(),
        )
        callback = getattr(bot.invites_cmd, "callback", bot.invites_cmd)

        with patch.object(bot.discord, "Member", FakeMember):
            asyncio.run(callback(interaction))

        self.assertEqual(state["defer"], {"ephemeral": True, "thinking": True})
        self.assertTrue(state["send"]["ephemeral"])
        self.assertIn("https://discord.gg/invite123", state["send"]["content"])
        self.assertEqual(state["send"]["embed"].image.url,
                         f"attachment://my_invite_{self.member_id}.png")
        self.assertEqual(state["send"]["file"].filename,
                         f"my_invite_{self.member_id}.png")
        state["send"]["file"].close()

    def test_legacy_cleanup_deletes_only_bot_invite_cards_and_clears_stored_ids(self):
        from pathlib import Path
        bot._db.executescript(Path('migrations/phase14_legacy_effect_intents.sql').read_text())
        tracked = _FakeMessage(600, discord.Embed(title="Old personal invite"), author_id=self.BOT_ID)
        tracked.attachments = [SimpleNamespace(filename=f"invite_card_{self.member_id}.png")]
        orphan = _FakeMessage(601, discord.Embed(title="Old duplicate invite"), author_id=self.BOT_ID)
        orphan.attachments = [SimpleNamespace(filename="invite_card_90000999.png")]
        member_message = _FakeMessage(602, discord.Embed(title="Member message"), author_id=self.member_id + 2)
        member_message.attachments = [SimpleNamespace(filename="invite_card_90000998.png")]
        hub = _FakeMessage(603, discord.Embed(title="Invite hub"), author_id=self.BOT_ID)
        self.channel = _FakePanelChannel(self.channel_id, [tracked, orphan, member_message, hub])
        self.channel.name = C.CH_INVITES
        self.guild.text_channels = [self.channel]
        bot._db.executemany(
            "INSERT INTO personal_invites "
            "(guild_id,user_id,code,message_id,channel_id,tier,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            [
                (self.guild_id, self.member_id, "invite123", tracked.id, self.channel_id,
                 "member", 1, 1),
                (self.guild_id, self.member_id + 1, "invite456", member_message.id, self.channel_id,
                 "member", 1, 1),
            ],
        )
        bot._db.commit()

        with patch.object(bot, "_LEGACY_MESSAGE_CLEANUP_ENABLED", True):
            removed, errors = asyncio.run(bot._cleanup_public_personal_invite_cards(self.guild))

        self.assertEqual(removed, 2)
        self.assertEqual(len(errors), 1)
        self.assertIn('للمراجعة', errors[0])
        self.assertTrue(tracked.deleted)
        self.assertTrue(orphan.deleted)
        self.assertFalse(member_message.deleted)
        self.assertFalse(hub.deleted)
        self.assertEqual(set(self.channel.messages), {member_message.id, hub.id})
        pointers = bot._db.execute(
            "SELECT message_id, channel_id FROM personal_invites WHERE guild_id=? ORDER BY user_id",
            (self.guild_id,),
        ).fetchall()
        self.assertEqual(pointers, [(0, 0), (member_message.id, self.channel_id)])


class RolesPanelPartialFailureTests(unittest.TestCase):
    BOT_ID = 70000011

    def setUp(self):
        self.guild_id = 90000201
        self.channel_id = 90000202
        bot._db.execute("DELETE FROM guild_cfg WHERE guild_id=?", (self.guild_id,))
        bot._db.commit()
        self.original_bot = bot.bot
        bot.bot = SimpleNamespace(user=SimpleNamespace(id=self.BOT_ID))

    def tearDown(self):
        bot.bot = self.original_bot
        bot._db.execute("DELETE FROM guild_cfg WHERE guild_id=?", (self.guild_id,))
        bot._db.commit()

    def test_failed_role_edit_keeps_panel_and_retry_leaves_duplicates(self):
        guild = SimpleNamespace(id=self.guild_id, text_channels=[])
        embeds = bot.roles_panel_embeds()
        for key, embed in zip(("roles_countries", "roles_ranks", "roles_alerts"), embeds, strict=True):
            C.bidi_fix_embed(embed)
            bot._mark_panel_embed(embed, key)
            C.bidi_fix_embed(embed)
        views = [bot.NationPanelView(guild), bot.GamesPanelView(guild), bot.StreamerPanelView(guild)]
        for view in views:
            bot._format_outgoing_view(view)
        roles_path = bot.asset_path("roles")
        role_gifs, image_shas = [], []
        if roles_path:
            for embed, view in zip(embeds, views, strict=False):
                embed.set_image(url="attachment://roles.gif")
                gif, sha = bot.panel_image.render_panel_gif(embed, view)
                role_gifs.append(gif)
                image_shas.append(sha)
        new_hashes = [
            bot._panel_fingerprint(None, embed, view, image_shas[index] if roles_path else "")
            for index, (embed, view) in enumerate(zip(embeds, views, strict=False))
        ]

        messages = []
        tracked_messages = []
        tracked_ids = []
        duplicates = []
        for index, (embed, view) in enumerate(zip(embeds, views, strict=False)):
            tracked_id = 300 + index
            tracked_ids.append(tracked_id)
            components = [SimpleNamespace(children=[_as_message_component(item) for item in view.children])]
            old_panel_embed = discord.Embed(title=f"Old role panel {index}")
            tracked = _FakeMessage(
                tracked_id, old_panel_embed, author_id=self.BOT_ID, components=components,
            )
            tracked_messages.append(tracked)
            if roles_path:
                tracked.attachments = [SimpleNamespace(filename="roles.gif")]
            messages.append(tracked)

            duplicate = _FakeMessage(
                250 + index, discord.Embed(title=f"Older role panel {index}"),
                author_id=self.BOT_ID, components=components,
            )
            duplicates.append(duplicate)
            messages.append(duplicate)
        member_copy = _FakeMessage(
            240, discord.Embed(title="Member message"), author_id=34567,
            components=messages[0].components,
        )
        messages.append(member_copy)

        tracked_messages[1].fail_edit = True
        channel = _FakePanelChannel(self.channel_id, messages)
        channel.name = C.CH_ROLES
        guild.text_channels = [channel]
        bot.save_cfg(self.guild_id, {
            "panels": {
                "roles_multi": tracked_ids,
                "roles_multi_hashes": ["stale"] * 3,
                "roles_img_sha": image_shas[0] if image_shas else "",
                "roles_multi_img_shas": ["stale"] * 3,
            }
        })

        changed, cleaned, errors = asyncio.run(bot._sync_roles_panels(guild))

        self.assertEqual(changed, 2)
        self.assertEqual(cleaned, 0)
        self.assertEqual(len(errors), 1)
        self.assertEqual(channel.sends, [])
        self.assertTrue(all(not message.deleted for message in tracked_messages + duplicates))
        saved = bot.get_cfg(self.guild_id)["panels"]
        self.assertEqual(saved["roles_multi"], tracked_ids)
        self.assertEqual(saved["roles_multi_hashes"], [new_hashes[0], "stale", new_hashes[2]])

        # Retry only the failed edit. Ambiguous duplicates and member messages remain untouched.
        tracked_messages[1].fail_edit = False
        changed, cleaned, errors = asyncio.run(bot._sync_roles_panels(guild))
        self.assertEqual((changed, cleaned, errors), (1, 0, []))
        self.assertTrue(all(not message.deleted for message in tracked_messages + duplicates))
        self.assertFalse(member_copy.deleted)



class LegacyNewsPanelCleanupTests(unittest.TestCase):
    BOT_ID = 70000016

    def setUp(self):
        self.guild_id = 90000251
        self.channel_id = 90000252
        bot._db.execute("DELETE FROM guild_cfg WHERE guild_id=?", (self.guild_id,))
        bot._db.commit()
        self.original_bot = bot.bot
        bot.bot = SimpleNamespace(user=SimpleNamespace(id=self.BOT_ID))

    def tearDown(self):
        bot.bot = self.original_bot
        bot._db.execute("DELETE FROM guild_cfg WHERE guild_id=?", (self.guild_id,))
        bot._db.commit()

    def test_legacy_bot_guides_are_removed_but_member_messages_are_preserved(self):
        title = "📢 دليل روم الأخبار والإنجازات ｜ News & Shortcuts Guide"
        canonical = _FakeMessage(
            510, discord.Embed(title=title), author_id=self.BOT_ID,
        )
        duplicate = _FakeMessage(
            509, discord.Embed(title=title), author_id=self.BOT_ID,
        )
        member_message = _FakeMessage(
            508, discord.Embed(title=title), author_id=99999,
        )
        channel = _FakePanelChannel(
            self.channel_id, [canonical, duplicate, member_message],
        )
        channel.name = C.CH_ANNOUNCE
        guild = SimpleNamespace(id=self.guild_id, text_channels=[channel])
        bot.save_cfg(self.guild_id, {"panels": {"announce_guide": {
            "ch": channel.id,
            "msg": canonical.id,
            "hash": "legacy",
        }}})

        with patch.object(bot, "_LEGACY_MESSAGE_CLEANUP_ENABLED", True):
            cleaned, errors = asyncio.run(bot._cleanup_legacy_bot_news_guides(guild))

        self.assertEqual(cleaned, 2)
        self.assertEqual(errors, [])
        self.assertTrue(canonical.deleted)
        self.assertTrue(duplicate.deleted)
        self.assertFalse(member_message.deleted)
        self.assertEqual(set(channel.messages), {member_message.id})
        self.assertNotIn("announce_guide", bot.get_cfg(self.guild_id)["panels"])


class FreeGameMonitorTests(unittest.TestCase):
    BOT_ID = 70000021

    def setUp(self):
        self.legacy_flag = patch.object(bot, "_LEGACY_FREE_GAME_PUBLISH_ENABLED", True)
        self.legacy_flag.start()
        self.addCleanup(self.legacy_flag.stop)
        self.guild_id = 90000301
        self.channel_id = 90000302
        bot._db.execute("DELETE FROM free_game_posts WHERE guild_id=?", (self.guild_id,))
        bot._db.execute("DELETE FROM free_game_sync_state WHERE guild_id=?", (self.guild_id,))
        bot._db.commit()
        self.original_bot = bot.bot
        bot.bot = SimpleNamespace(user=SimpleNamespace(id=self.BOT_ID))
        self.guild = SimpleNamespace(id=self.guild_id)
        self.channel = _FakePanelChannel(self.channel_id)

    def tearDown(self):
        bot.bot = self.original_bot
        bot._db.execute("DELETE FROM free_game_posts WHERE guild_id=?", (self.guild_id,))
        bot._db.execute("DELETE FROM free_game_sync_state WHERE guild_id=?", (self.guild_id,))
        bot._db.commit()

    def test_legacy_offer_guard_does_not_publish(self):
        with (patch.object(bot, "_LEGACY_FREE_GAME_PUBLISH_ENABLED", False),
              self.assertRaises(RuntimeError)):
            asyncio.run(bot._process_free_game_offers(self.guild, self.channel, []))
        self.assertEqual(self.channel.sends, [])

    @staticmethod
    def _offer(offer_id, title=None):
        return {
            "id": offer_id,
            "title": title or f"Free game {offer_id}",
            "type": "Game",
            "status": "Active",
            "description": "A limited-time game giveaway.",
            "platforms": "PC, Steam",
            "worth": "$19.99",
            "image": "https://www.gamerpower.com/offers/1/game.jpg",
            "published_date": "2026-12-03 12:00:00",
            "end_date": "2027-12-03 23:59:00",
            "gamerpower_url": f"https://www.gamerpower.com/free-game-{offer_id}",
            "open_giveaway_url": f"https://www.gamerpower.com/open/free-game-{offer_id}",
            "store_url": f"https://store.steampowered.com/app/{offer_id}/game-{offer_id}/",
        }

    def test_initial_scan_limits_backlog_then_new_offer_posts_once_with_claim_and_source(self):
        initial = [self._offer(201 + index) for index in range(4)]
        result = asyncio.run(bot._process_free_game_offers(self.guild, self.channel, initial))
        self.assertEqual(result["baseline"], 1)
        self.assertEqual(result["posted"], 3)
        self.assertEqual(len(self.channel.sends), 3)

        second = self._offer(102, "A new Epic game")
        second["store_url"] = "https://store.epicgames.com/en-US/p/a-new-epic-game"
        current = [*initial, second]
        result = asyncio.run(bot._process_free_game_offers(self.guild, self.channel, current))
        self.assertEqual(result["posted"], 1)
        self.assertEqual(len(self.channel.sends), 4)
        sent = self.channel.sends[-1]
        self.assertIn("A new Epic game", sent["embed"].title)
        self.assertEqual(sent["embed"].image.url, second["image"])
        self.assertIn("GP#102", C._BIDI_CLEAN_RX.sub("", sent["embed"].footer.text))
        self.assertEqual(sent["view"].children[0].url, second["store_url"])
        self.assertIn("Epic Games Store", sent["view"].children[0].label)
        self.assertEqual(sent["view"].children[1].url, second["gamerpower_url"])

        again = asyncio.run(bot._process_free_game_offers(self.guild, self.channel, current))
        self.assertEqual(again["posted"], 0)
        self.assertEqual(len(self.channel.sends), 4)
        row = bot._db.execute(
            "SELECT state, message_id FROM free_game_posts WHERE guild_id=? AND offer_id='102'",
            (self.guild_id,),
        ).fetchone()
        self.assertEqual(row[0], "posted")
        self.assertIsNotNone(row[1])

    def test_pending_send_failure_retries_without_marking_a_false_success(self):
        asyncio.run(bot._process_free_game_offers(self.guild, self.channel, []))
        self.channel.fail_send = True
        offer = self._offer(103)
        failed = asyncio.run(bot._process_free_game_offers(self.guild, self.channel, [offer]))
        self.assertEqual(failed["posted"], 0)
        self.assertTrue(failed["errors"])
        state = bot._db.execute(
            "SELECT state, message_id FROM free_game_posts WHERE guild_id=? AND offer_id='103'",
            (self.guild_id,),
        ).fetchone()
        self.assertEqual(state[0], "pending")
        self.assertIsNone(state[1])

        self.channel.fail_send = False
        retried = asyncio.run(bot._process_free_game_offers(self.guild, self.channel, [offer]))
        self.assertEqual(retried["posted"], 1)
        self.assertEqual(len(self.channel.sends), 2)

    def test_reconciliation_requires_an_exact_offer_id_not_a_numeric_prefix(self):
        embed = discord.Embed(title="A different offer")
        embed.set_footer(text="Powered by GamerPower • GP#102 • Clan of Brothers")
        message = _FakeMessage(778, embed, author_id=self.BOT_ID)
        self.channel = _FakePanelChannel(self.channel_id, [message])

        prefix_match = asyncio.run(bot._find_posted_free_game(self.channel, "10"))
        exact_match = asyncio.run(bot._find_posted_free_game(self.channel, "102"))

        self.assertIsNone(prefix_match)
        self.assertIs(exact_match, message)

    def test_pending_post_is_reconciled_from_discord_history_after_restart_window(self):
        asyncio.run(bot._process_free_game_offers(self.guild, self.channel, []))
        offer = self._offer(104)
        bot._db.execute(
            "INSERT INTO free_game_posts(guild_id, offer_id, state, first_seen_at) "
            "VALUES(?, ?, 'pending', ?)",
            (self.guild_id, "104", 1.0),
        )
        bot._db.commit()
        previous = discord.Embed(title=offer["title"])
        previous.set_footer(text="Powered by GamerPower • GP#104")
        posted_message = _FakeMessage(
            777, previous, author_id=self.BOT_ID, channel=self.channel,
        )
        self.channel.messages[posted_message.id] = posted_message

        result = asyncio.run(bot._process_free_game_offers(self.guild, self.channel, [offer]))

        self.assertEqual(result["recovered"], 1)
        self.assertEqual(result["posted"], 0)
        self.assertEqual(self.channel.sends, [])
        row = bot._db.execute(
            "SELECT state, message_id FROM free_game_posts WHERE guild_id=? AND offer_id='104'",
            (self.guild_id,),
        ).fetchone()
        self.assertEqual(row, ("posted", posted_message.id))

    def test_claim_button_requires_https_page_on_an_allowlisted_official_store(self):
        no_store_page = self._offer(105)
        no_store_page.pop("store_url")
        self.assertIsNone(bot._normalize_gamerpower_offer(no_store_page))

        lookalike = self._offer(106)
        lookalike["store_url"] = "https://store.steampowered.com.attacker.example/app/1"
        self.assertIsNone(bot._normalize_gamerpower_offer(lookalike))

        insecure = self._offer(107)
        insecure["store_url"] = "http://store.steampowered.com/app/1"
        self.assertIsNone(bot._normalize_gamerpower_offer(insecure))

        intermediary_only = self._offer(108)
        intermediary_only["store_url"] = intermediary_only["open_giveaway_url"]
        self.assertIsNone(bot._normalize_gamerpower_offer(intermediary_only))

        store_search = self._offer(109)
        store_search["store_url"] = "https://store.steampowered.com/search/?term=game"
        self.assertIsNone(bot._normalize_gamerpower_offer(store_search))

        generic_epic_page = self._offer(110)
        generic_epic_page["store_url"] = "https://store.epicgames.com/en-US/"
        self.assertIsNone(bot._normalize_gamerpower_offer(generic_epic_page))

    def test_unverified_offer_is_skipped_without_publishing_or_advancing_baseline(self):
        offer = self._offer(109)
        offer.pop("store_url")

        result = asyncio.run(
            bot._process_free_game_offers(self.guild, self.channel, [offer])
        )

        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["posted"], 0)
        self.assertEqual(self.channel.sends, [])
        state = bot._db.execute(
            "SELECT 1 FROM free_game_sync_state WHERE guild_id=?", (self.guild_id,)
        ).fetchone()
        post = bot._db.execute(
            "SELECT 1 FROM free_game_posts WHERE guild_id=? AND offer_id='109'",
            (self.guild_id,),
        ).fetchone()
        self.assertIsNone(state)
        self.assertIsNone(post)

    def test_excludes_dlc_loot_weekends_trials_and_free_to_play_offers(self):
        non_claimable = (
            "Limited time free weekend",
            "Free trial version",
            "Free-to-play game giveaway",
            "Demo available now",
            "Cosmetic loot pack",
            "Downloadable content for the game",
            "Free in-game items",
            "Free cosmetics",
            "Full game available to play this weekend",
            "Expansion pack for the game",
        )
        for index, description in enumerate(non_claimable, 110):
            with self.subTest(description=description):
                offer = self._offer(index)
                offer["description"] = description
                self.assertIsNone(bot._normalize_gamerpower_offer(offer))

        loot = self._offer(120)
        loot["type"] = "loot"
        self.assertIsNone(bot._normalize_gamerpower_offer(loot))

    def test_gamerpower_redirect_can_resolve_only_to_a_verified_store(self):
        store_url = "https://store.steampowered.com/app/12345/example-game/"

        class _FakeResponse:
            status = 302
            def __init__(self):
                self.headers = {"Location": store_url}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

        class _FakeSession:
            def __init__(self):
                self.calls = []

            def get(self, url, *, allow_redirects):
                self.calls.append((url, allow_redirects))
                return _FakeResponse()

        session = _FakeSession()
        resolved = asyncio.run(
            bot._resolve_gamerpower_store_url(
                session, "https://www.gamerpower.com/open/example-game"
            )
        )
        self.assertEqual(resolved, store_url)
        self.assertEqual(len(session.calls), 1)
        self.assertFalse(session.calls[0][1])

    def test_gamerpower_intermediary_link_is_never_used_as_claim_destination(self):
        offer = self._offer(121)
        normalized = bot._normalize_gamerpower_offer(offer)
        self.assertIsNotNone(normalized)
        view = bot._free_game_view(normalized)
        self.assertEqual(view.children[0].url, offer["store_url"])
        self.assertNotEqual(view.children[0].url, offer["open_giveaway_url"])
        self.assertEqual(view.children[1].url, offer["gamerpower_url"])

    def test_fetch_resolves_store_pages_and_leaves_unverified_redirects_unclaimable(self):
        direct = self._offer(122)
        resolvable = self._offer(123)
        resolvable.pop("store_url")
        blocked = self._offer(124)
        blocked.pop("store_url")
        offers = [direct, resolvable, blocked]
        store_url = "https://store.epicgames.com/en-US/p/resolvable-game"

        class _FakeResponse:
            def __init__(self, status=200, *, headers=None):
                self.status = status
                self.headers = headers or {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

        class _FakeSession:
            def __init__(self):
                self.calls = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if url.endswith("free-game-123"):
                    return _FakeResponse(status=302, headers={"Location": store_url})
                return _FakeResponse(
                    status=302,
                    headers={"Location": "https://not-a-store.example/claim"},
                )

        sessions = []
        original_client_session = bot.aiohttp.ClientSession

        def _client_session(**kwargs):
            session = _FakeSession()
            sessions.append(session)
            return session

        bot.aiohttp.ClientSession = _client_session
        try:
            # H29: جلب واجهة GamerPower يتم حصريًا عبر safe_source_fetch.fetch_gamerpower؛
            # الجلسة الخام الوحيدة المتبقية هي جلسة تحويل الروابط المثبّتة على المضيف.
            with patch.object(safe_source_fetch, "fetch_gamerpower",
                              new=AsyncMock(return_value=offers)) as guarded_fetch:
                fetched = asyncio.run(bot._fetch_free_game_offers())
        finally:
            bot.aiohttp.ClientSession = original_client_session

        guarded_fetch.assert_awaited_once()
        self.assertEqual(len(sessions), 1)
        self.assertEqual(fetched[0]["store_url"], direct["store_url"])
        self.assertEqual(fetched[1]["store_url"], store_url)
        self.assertNotIn("store_url", fetched[2])
        self.assertTrue(all(kwargs.get("allow_redirects") is False for _, kwargs in sessions[0].calls))


class FullRepairStickySafetyTests(unittest.TestCase):
    def test_delta_update_marks_only_successful_migrations_and_retries_failures(self):
        guild_id = 90000011
        calls = {"success": 0, "failure": 0}
        guild = SimpleNamespace(
            id=guild_id,
            me=SimpleNamespace(
                guild_permissions=SimpleNamespace(administrator=True),
            ),
        )

        async def success(_guild):
            calls["success"] += 1
            return "completed"

        async def failure(_guild):
            calls["failure"] += 1
            raise RuntimeError("temporary failure")

        migrations = (
            ("test_success", "Successful migration", success),
            ("test_failure", "Retryable migration", failure),
        )
        bot._db.execute("DELETE FROM applied_updates WHERE guild_id=?", (guild_id,))
        bot._db.commit()
        try:
            with patch.object(bot, "_ensure_baseline_updates"), patch.object(
                bot, "LIVE_UPDATE_MIGRATIONS", migrations,
            ):
                first_done, first_errors = asyncio.run(bot.run_delta_update(guild))
                first_applied = bot._get_applied_updates(guild_id)
                second_done, second_errors = asyncio.run(bot.run_delta_update(guild))
                second_applied = bot._get_applied_updates(guild_id)

            self.assertEqual([item[0] for item in first_done], ["test_success"])
            self.assertEqual(len(first_errors), 1)
            self.assertIn("test_failure", first_errors[0])
            self.assertEqual(set(first_applied), {"test_success"})
            self.assertEqual(second_done, [])
            self.assertEqual(len(second_errors), 1)
            self.assertEqual(calls, {"success": 1, "failure": 2})
            self.assertEqual(set(second_applied), {"test_success"})
        finally:
            bot._db.execute("DELETE FROM applied_updates WHERE guild_id=?", (guild_id,))
            bot._db.commit()

    def test_full_repair_routes_through_setup_reconciliation(self):
        source = inspect.getsource(bot.run_full_setup_repair)
        self.assertIn("run_delta_update(guild)", source)
        self.assertIn("run_setup(guild)", source)
        self.assertNotIn("run_live_update", source)

        async def exercise():
            with patch.object(
                bot, "run_delta_update", new_callable=AsyncMock,
                return_value=([("migration", "title", "done")], []),
            ) as delta, patch.object(
                bot, "run_setup", new_callable=AsyncMock,
                return_value=(2, [], {"categories": 7, "streamer_channels": 3}),
            ) as setup, patch.object(
                # [عقد F-06] خطوتا التقارب الإضافيتان تُسخرَيان هنا لأن هذا الاختبار
                # يتحقق من التوجيه فقط؛ سلوكهما الحقيقي مغطى في اختبارات الدوال نفسها.
                bot, "_cleanup_retired_resources", new_callable=AsyncMock, return_value=3,
            ) as cleanup, patch.object(
                bot, "_sync_guild_icon", new_callable=AsyncMock, return_value=True,
            ) as icon:
                result = await bot.run_full_setup_repair(SimpleNamespace(id=123))
                delta.assert_awaited_once()
                setup.assert_awaited_once()
                cleanup.assert_awaited_once()
                icon.assert_awaited_once()
                self.assertEqual(result[0], [("migration", "title", "done")])
                self.assertEqual(result[1], 2)
                self.assertEqual(result[2]["streamer_channels"], 3)
                self.assertEqual(result[2]["retired_cleaned"], 3)
                self.assertTrue(result[2]["icon_updated"])
                self.assertEqual(result[3], [])

        asyncio.run(exercise())

    def test_sticky_edit_failure_and_retry_preserve_message(self):
        guild_id = 90000001
        channel_id = 90000002
        message_id = 90000003
        bot_id = 70000002
        old_deploy = F.deploy_all_sticky_guides
        old_bot = F.bot

        async def forbidden_deploy(*args, **kwargs):
            raise AssertionError("full repair must not perform an unconditional sticky deployment")

        F.deploy_all_sticky_guides = forbidden_deploy
        F.bot = SimpleNamespace(user=SimpleNamespace(id=bot_id))
        view = F.StickyGuideView("chat")
        components = [SimpleNamespace(children=[_as_message_component(item) for item in view.children])]
        message = _FakeMessage(
            message_id, discord.Embed(description="Old sticky copy"),
            author_id=bot_id, components=components,
        )
        channel = _FakeChannel(channel_id, message)
        guild = SimpleNamespace(id=guild_id, text_channels=[channel])
        F.db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
        F.db.execute(
            "INSERT INTO sticky_state(channel_id,guild_id,kind,message_id) VALUES(?,?,?,?)",
            (channel_id, guild_id, "chat", message_id),
        )
        F.db.commit()
        F._STICKY_MSG_IDS.pop(channel_id, None)

        try:
            message.fail_edit = True
            changed, errors = asyncio.run(bot._refresh_sticky_guides_safe(guild))
            self.assertEqual(changed, 0)
            self.assertEqual(len(errors), 1)
            self.assertFalse(message.deleted)
            self.assertEqual(channel.sends, [])

            message.fail_edit = False
            changed, errors = asyncio.run(bot._refresh_sticky_guides_safe(guild))
            self.assertEqual((changed, errors), (1, []))
            self.assertFalse(message.deleted)
            self.assertEqual(message.content, F._build_sticky_content("chat"))
            self.assertEqual(message.embeds, [])
            self.assertEqual(channel.sends, [])
            stored_id = F.db.execute(
                "SELECT message_id FROM sticky_state WHERE channel_id=?", (channel_id,),
            ).fetchone()[0]
            self.assertEqual(stored_id, message.id)

            changed, errors = asyncio.run(bot._refresh_sticky_guides_safe(guild))
            self.assertEqual((changed, errors), (0, []))
            message.components[0].children[0].label = "Stale button label"
            changed, errors = asyncio.run(bot._refresh_sticky_guides_safe(guild))
            self.assertEqual((changed, errors), (1, []))
            self.assertFalse(message.deleted)
            self.assertEqual(channel.sends, [])
            changed, errors = asyncio.run(bot._refresh_sticky_guides_safe(guild))
            self.assertEqual((changed, errors), (0, []))
        finally:
            F.deploy_all_sticky_guides = old_deploy
            F.bot = old_bot
            F.db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
            F.db.commit()
            F._STICKY_MSG_IDS.pop(channel_id, None)

    def test_automatic_sticky_refresh_never_reposts_or_deletes(self):
        guild_id = 90000021
        channel_id = 90000022
        bot_id = 70000003
        old_bot = F.bot
        F.bot = SimpleNamespace(user=SimpleNamespace(id=bot_id))

        def _components():
            view = F._build_sticky_view("chat")
            return [SimpleNamespace(children=[_as_message_component(item) for item in view.children])]

        canonical = _FakeMessage(
            90000023, discord.Embed(description="Old sticky copy"),
            author_id=bot_id, components=_components(),
        )
        duplicate = _FakeMessage(
            90000024, discord.Embed(description="Older sticky copy"),
            author_id=bot_id, components=_components(),
        )
        member_message = _FakeMessage(
            90000025, discord.Embed(description="Member message"),
            author_id=123456, components=_components(),
        )
        channel = _FakeChannel(channel_id, canonical)
        channel.messages[duplicate.id] = duplicate
        channel.messages[member_message.id] = member_message
        duplicate.channel = channel
        member_message.channel = channel
        guild = SimpleNamespace(id=guild_id)
        channel.guild = guild
        F.db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
        F.db.execute(
            "INSERT INTO sticky_state(channel_id,guild_id,kind,message_id) VALUES(?,?,?,?)",
            (channel_id, guild_id, "chat", canonical.id),
        )
        F.db.commit()
        F._STICKY_MSG_IDS.pop(channel_id, None)

        try:
            canonical.fail_edit = True
            changed = asyncio.run(F._post_or_refresh_sticky(channel, "chat", force_replace=True))
            self.assertFalse(changed)
            self.assertFalse(canonical.deleted)
            self.assertFalse(duplicate.deleted)

            canonical.fail_edit = False
            changed = asyncio.run(F._post_or_refresh_sticky(channel, "chat", force_replace=True))
            self.assertTrue(changed)
            self.assertFalse(canonical.deleted)
            self.assertFalse(duplicate.deleted)
            self.assertFalse(member_message.deleted)
            self.assertEqual(channel.sends, [])
        finally:
            F.bot = old_bot
            F.db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
            F.db.commit()
            F._STICKY_MSG_IDS.pop(channel_id, None)

    def test_untracked_sticky_is_never_reposted_or_automatically_adopted(self):
        guild_id, channel_id, bot_id = 91000021, 91000022, 71000003
        old_bot = F.bot
        F.bot = SimpleNamespace(user=SimpleNamespace(id=bot_id))
        view = F._build_sticky_view("chat")
        components = [SimpleNamespace(children=[_as_message_component(item) for item in view.children])]
        old = _FakeMessage(102, discord.Embed(description="Old"), author_id=bot_id, components=components)
        channel = _FakeChannel(channel_id, old)
        channel.guild = SimpleNamespace(id=guild_id)
        F.db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
        F.db.commit()
        F._STICKY_MSG_IDS.pop(channel_id, None)
        try:
            self.assertFalse(asyncio.run(F._post_or_refresh_sticky(channel, "chat")))
            self.assertEqual(channel.sends, [])
            self.assertFalse(old.deleted)
            self.assertEqual(old.edits, [])
            self.assertIsNone(F.db.execute(
                "SELECT message_id FROM sticky_state WHERE channel_id=?", (channel_id,)).fetchone())
        finally:
            F.bot = old_bot
            F._STICKY_MSG_IDS.pop(channel_id, None)
            F.db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
            F.db.commit()

    def test_sticky_history_error_does_not_trigger_a_blind_send(self):
        guild_id, channel_id = 91000031, 91000032
        old_bot = F.bot
        F.bot = SimpleNamespace(user=SimpleNamespace(id=71000004))
        class NoHistoryChannel(_FakeChannel):
            async def history(self, limit=100):
                raise RuntimeError("history unavailable")
                yield  # pragma: no cover
        channel = NoHistoryChannel(channel_id, _FakeMessage(103, None))
        channel.guild = SimpleNamespace(id=guild_id)
        F.db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
        F.db.commit()
        F._STICKY_MSG_IDS.pop(channel_id, None)
        try:
            self.assertFalse(asyncio.run(F._post_or_refresh_sticky(channel, "chat")))
            self.assertEqual(channel.sends, [])
        finally:
            F.bot = old_bot
            F._STICKY_MSG_IDS.pop(channel_id, None)
            F.db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
            F.db.commit()

    def test_sticky_refresh_edits_tracked_and_leaves_duplicates(self):
        guild_id = 90000011
        channel_id = 90000012
        message_id = 90000013
        bot_id = 70000002
        old_feature_bot = F.bot
        F.bot = SimpleNamespace(user=SimpleNamespace(id=bot_id))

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
        F.db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
        F.db.execute(
            "INSERT INTO sticky_state(channel_id,guild_id,kind,message_id) VALUES(?,?,?,?)",
            (channel_id, guild_id, "chat", message_id),
        )
        F.db.commit()
        F._STICKY_MSG_IDS.pop(channel_id, None)

        try:
            created_stream = SimpleNamespace(
                id=channel_id + 1000,
                name="creator-youtube-chat",
                topic="creator_id=12345;platform=youtube;kind=chat",
                category=None,
            )
            stream_guild = SimpleNamespace(
                id=guild_id, text_channels=[channel, created_stream],
            )
            changed, unchanged, errors = asyncio.run(
                F.refresh_sticky_guides_diff(stream_guild),
            )
            self.assertEqual((changed, unchanged, errors), (1, 0, []))
            self.assertFalse(canonical.deleted)
            self.assertFalse(duplicate.deleted)
            self.assertFalse(member_message.deleted)
            current_id = F.db.execute(
                "SELECT message_id FROM sticky_state WHERE channel_id=?", (channel_id,),
            ).fetchone()[0]
            current_message = channel.messages[current_id]
            self.assertEqual(current_message.id, canonical.id)
            self.assertEqual(current_message.content, F._build_sticky_content("chat"))
            self.assertEqual(current_message.embeds, [])
            self.assertEqual(set(channel.messages), {canonical.id, duplicate.id, member_message.id})
            self.assertEqual(len(channel.sends), 0)

            changed, unchanged, errors = asyncio.run(F.refresh_sticky_guides_diff(guild))
            self.assertEqual((changed, unchanged, errors), (0, 1, []))
            self.assertEqual(len(current_message.edits), 1)
            self.assertEqual(len(channel.sends), 0)
        finally:
            F.bot = old_feature_bot
            F.db.execute("DELETE FROM sticky_state WHERE channel_id=?", (channel_id,))
            F.db.commit()
            F._STICKY_MSG_IDS.pop(channel_id, None)


class LiveAlertSafetyTests(unittest.TestCase):
    GUILD_ID = 90000601
    OWNER_ID = 90000602

    def tearDown(self):
        bot._db.execute("DELETE FROM streamer_channels WHERE guild_id=?", (self.GUILD_ID,))
        bot._db.execute("DELETE FROM streamer_platform_state WHERE guild_id=?", (self.GUILD_ID,))
        bot._db.execute("DELETE FROM streamers WHERE guild_id=?", (self.GUILD_ID,))
        bot._db.commit()

    def test_live_urls_must_use_https_and_the_selected_platform_domain(self):
        accepted = {
            "youtube": "https://www.youtube.com/watch?v=video",
            "twitch": "https://www.twitch.tv/creator",
            "kick": "https://kick.com/creator",
            "tiktok": "https://www.tiktok.com/@creator/live",
            "facebook": "https://fb.watch/abc123/",
        }
        for platform, url in accepted.items():
            with self.subTest(platform=platform):
                self.assertEqual(bot._safe_live_url(platform, url), url)

        rejected = (
            ("youtube", "http://youtube.com/watch?v=video"),
            ("youtube", "https://youtube.com.evil.example/watch?v=video"),
            ("twitch", "https://kick.com/creator"),
            ("kick", "https://user@kick.com/creator"),
            ("tiktok", "https://www.tiktok.com:8443/@creator/live"),
            ("facebook", "https://evil.example/redirect?to=facebook.com"),
            ("unknown", "https://youtube.com/watch?v=video"),
        )
        for platform, url in rejected:
            with self.subTest(platform=platform, url=url):
                self.assertIsNone(bot._safe_live_url(platform, url))

    def test_legacy_fixed_and_previous_archive_channels_are_deleted_by_name(self):
        alias_name = next(
            alias for alias, canonical in C.LEGACY_CHANNEL_RENAMES.items()
            if canonical == C.CH_STREAM_YOUTUBE
        )
        archive_name = C.LEGACY_STREAM_ARCHIVE_CHANNEL_NAMES[C.CH_STREAM_YOUTUBE]
        old_creator_prefix = next(
            prefix for prefix in C.LEGACY_STREAM_CATEGORY_PREFIXES
            if C.normalize_discord_name(prefix) != C.normalize_discord_name(C.CAT_STREAMS)
        )

        class FakeChannel:
            def __init__(self, channel_id, name, fail=False):
                self.id = channel_id
                self.name = name
                self.fail = fail
                self.deleted = False
                self.history_calls = 0

            async def history(self, limit=25):
                self.history_calls += 1
                if False:
                    yield None

            async def delete(self, reason=None):
                if self.fail:
                    raise RuntimeError("permission denied")
                self.deleted = True

        creator_channel = FakeChannel(90000636, C.CH_STREAM_YOUTUBE)
        category_creator_channel = FakeChannel(90000637, C.CH_STREAM_TWITCH)
        category_creator_channel.category = SimpleNamespace(
            name=f"{old_creator_prefix} — Existing Creator",
        )
        channels = [
            FakeChannel(90000631, C.CH_STREAM_YOUTUBE),
            FakeChannel(90000632, alias_name),
            FakeChannel(90000633, archive_name),
            FakeChannel(90000634, "member-created-channel"),
            FakeChannel(90000635, C.CH_STREAM_TWITCH, fail=True),
            creator_channel,
            category_creator_channel,
        ]
        bot._db.execute(
            "INSERT OR REPLACE INTO streamers(guild_id,user_id,ch_live) VALUES(?,?,?)",
            (self.GUILD_ID, self.OWNER_ID, creator_channel.id),
        )
        bot._db.commit()
        guild = SimpleNamespace(id=self.GUILD_ID, text_channels=channels)
        creator_channel.guild = guild
        errors = []

        with patch.object(bot, "_LEGACY_CHANNEL_CLEANUP_ENABLED", True):
            removed = asyncio.run(bot._delete_legacy_stream_platform_channels(guild, errors))

        self.assertEqual(removed, 3)
        self.assertTrue(all(channel.deleted for channel in channels[:3]))
        self.assertFalse(channels[3].deleted)
        self.assertFalse(channels[4].deleted)
        self.assertFalse(creator_channel.deleted)
        self.assertFalse(category_creator_channel.deleted)
        self.assertTrue(F._is_creator_stream_channel(creator_channel))
        self.assertTrue(F._is_creator_stream_channel(category_creator_channel))
        asyncio.run(F.deploy_all_sticky_guides(guild))
        self.assertEqual(creator_channel.history_calls, 0)
        self.assertEqual(category_creator_channel.history_calls, 0)
        self.assertEqual(len(errors), 1)
        self.assertIn(C.CH_STREAM_TWITCH, errors[0])

    def test_platform_channels_and_live_state_are_independent(self):
        bot._db.execute(
            "INSERT OR REPLACE INTO streamers(guild_id,user_id,platforms) VALUES(?,?,?)",
            (self.GUILD_ID, self.OWNER_ID, '{"facebook":"page","kick":"channel","youtube":"UC12345678901234567890"}'),
        )
        bot._db.executemany(
            "INSERT OR REPLACE INTO streamer_channels "
            "(guild_id,user_id,platform,kind,channel_id,active) VALUES(?,?,?,?,?,1)",
            [
                (self.GUILD_ID, self.OWNER_ID, "facebook", "live", 90000611),
                (self.GUILD_ID, self.OWNER_ID, "kick", "live", 90000612),
                (self.GUILD_ID, self.OWNER_ID, "youtube", "videos", 90000613),
            ],
        )
        bot._db.executemany(
            "INSERT OR REPLACE INTO streamer_platform_state "
            "(guild_id,user_id,platform,is_live,auto_live,live_until,last_video_id) "
            "VALUES(?,?,?,1,1,?,?)",
            [
                (self.GUILD_ID, self.OWNER_ID, "facebook", time.time() + 3600, None),
                (self.GUILD_ID, self.OWNER_ID, "kick", time.time() + 3600, None),
            ],
        )
        bot._refresh_streamer_live_summary(self.GUILD_ID, self.OWNER_ID)
        bot._db.commit()

        self.assertEqual(
            bot._streamer_channel_id(self.GUILD_ID, self.OWNER_ID, "facebook", "live"),
            90000611,
        )
        self.assertEqual(
            bot._streamer_channel_id(self.GUILD_ID, self.OWNER_ID, "kick", "live"),
            90000612,
        )
        self.assertEqual(
            bot._streamer_channel_id(self.GUILD_ID, self.OWNER_ID, "youtube", "videos"),
            90000613,
        )
        self.assertEqual(
            bot._resolve_channel_streamer_owner(self.GUILD_ID, 90000611), self.OWNER_ID,
        )
        self.assertEqual(
            bot._streamer_platform_state(self.GUILD_ID, self.OWNER_ID, "facebook")[:2],
            (1, 1),
        )
        self.assertEqual(
            bot._streamer_platform_state(self.GUILD_ID, self.OWNER_ID, "kick")[:2],
            (1, 1),
        )
        self.assertEqual(
            bot._stream_decide(False, None, {"live": True}, "facebook"), ["live_on"],
        )
        self.assertEqual(
            bot._stream_decide(False, None, {"live": True}, "kick"), ["live_on"],
        )
        self.assertEqual(
            bot._stream_decide(False, None, {"live": False, "video_id": "x"}, "kick"),
            [],
        )

    def test_automatic_live_post_targets_only_the_matching_creator_platform_channel(self):
        bot._db.execute(
            "INSERT OR REPLACE INTO streamer_channels "
            "(guild_id,user_id,platform,kind,channel_id,active) VALUES(?,?,?,'live',?,1)",
            (self.GUILD_ID, self.OWNER_ID, "facebook", 90000621),
        )
        bot._db.commit()

        class FakeTextChannel:
            def __init__(self, channel_id):
                self.id = channel_id

        facebook_channel = FakeTextChannel(90000621)
        other_channel = FakeTextChannel(90000622)
        channels = {facebook_channel.id: facebook_channel, other_channel.id: other_channel}
        member = SimpleNamespace(id=self.OWNER_ID)
        guild = SimpleNamespace(
            id=self.GUILD_ID,
            get_channel=lambda channel_id: channels.get(channel_id),
            get_member=lambda user_id: member if user_id == self.OWNER_ID else None,
            get_role=lambda _role_id: None,
        )

        async def exercise():
            with patch.object(bot.discord, "TextChannel", FakeTextChannel), patch.object(
                bot, "_publish_live_alert", new_callable=AsyncMock,
                return_value=(True, None),
            ) as publish:
                result = await bot._post_live(
                    guild, self.OWNER_ID, None, "facebook",
                    {"live": True, "url": "https://www.facebook.com/page/live"},
                )
                publish.assert_awaited_once()
                self.assertIs(publish.await_args.args[2], facebook_channel)
                self.assertEqual(publish.await_args.args[4], "facebook")
                return result

        self.assertTrue(asyncio.run(exercise()))

    def test_live_alert_uses_the_creator_platform_channel_and_saved_theme_only(self):
        bot._db.execute(
            "INSERT OR REPLACE INTO streamers(guild_id,user_id,theme_key) VALUES(?,?,?)",
            (self.GUILD_ID, self.OWNER_ID, "ocean"),
        )
        bot._db.commit()
        member = SimpleNamespace(
            id=self.OWNER_ID,
            display_name="Creator",
            display_avatar=SimpleNamespace(url="https://cdn.example/avatar.png"),
        )
        creator_room = SimpleNamespace(send=AsyncMock())

        async def exercise():
            with patch.object(
                bot, "make_live_card", new_callable=AsyncMock,
                return_value=io.BytesIO(b"png"),
            ) as make_card, patch.object(bot, "push_presence_alert") as presence:
                result = await bot._publish_live_alert(
                    SimpleNamespace(id=self.GUILD_ID), member, creator_room, None,
                    "youtube", safe_url="https://www.youtube.com/watch?v=video",
                )
                make_card.assert_awaited_once()
                self.assertEqual(make_card.await_args.kwargs["theme_color"], 0x3498DB)
                presence.assert_called_once()
                return result

        result = asyncio.run(exercise())
        self.assertEqual(result, (True, None))
        creator_room.send.assert_awaited_once()
        kwargs = creator_room.send.await_args.kwargs
        self.assertEqual(kwargs["embed"].color.value, 0x3498DB)
        self.assertIn("أزرق محيطي", kwargs["embed"].footer.text)
        self.assertTrue(kwargs["allowed_mentions"].everyone is False)


class StreamerCategoryLayoutTests(unittest.TestCase):
    GUILD_ID = 90000651
    OWNER_ID = 90000652

    def tearDown(self):
        bot._db.execute("DELETE FROM streamer_effect_intents WHERE guild_id=?", (self.GUILD_ID,))
        bot._db.execute("DELETE FROM streamer_channels WHERE guild_id=?", (self.GUILD_ID,))
        bot._db.execute("DELETE FROM streamers WHERE guild_id=?", (self.GUILD_ID,))
        bot._db.commit()

    def test_each_creator_gets_a_named_category_and_platform_specific_channels(self):
        pharaoh = SimpleNamespace(display_name="Pharaoh", name="pharaoh")
        nile = SimpleNamespace(display_name="Nile", name="nile")
        pharaoh_category = bot._creator_category_name(pharaoh, self.OWNER_ID)
        nile_category = bot._creator_category_name(nile, self.OWNER_ID + 1)

        self.assertTrue(pharaoh_category.startswith(f"{C.CAT_STREAMS} — Pharaoh"))
        self.assertTrue(nile_category.startswith(f"{C.CAT_STREAMS} — Nile"))
        self.assertIn(str(self.OWNER_ID), pharaoh_category)
        self.assertIn(str(self.OWNER_ID + 1), nile_category)
        self.assertNotEqual(pharaoh_category, nile_category)
        self.assertTrue(bot._is_streamer_category_name(pharaoh_category))
        self.assertTrue(bot._is_streamer_category_name(C.CAT_STREAMS))
        legacy_prefix = next(
            prefix for prefix in C.LEGACY_STREAM_CATEGORY_PREFIXES
            if C.normalize_discord_name(prefix) != C.normalize_discord_name(C.CAT_STREAMS)
        )
        self.assertTrue(bot._is_streamer_category_name(f"{legacy_prefix} — Old Creator"))
        self.assertFalse(bot._is_streamer_category_name("💬 ┇ General"))

        youtube_live = bot._creator_platform_channel_name("youtube", "live")
        youtube_videos = bot._creator_platform_channel_name("youtube", "videos")
        facebook_live = bot._creator_platform_channel_name("facebook", "live")
        kick_live = bot._creator_platform_channel_name("kick", "live")
        self.assertEqual(len({youtube_live, youtube_videos, facebook_live, kick_live}), 4)
        self.assertIn("youtube-live", youtube_live)
        self.assertIn("youtube-videos", youtube_videos)
        self.assertIn("facebook-live", facebook_live)
        self.assertIn("kick-live", kick_live)

    def test_sync_creates_distinct_per_creator_categories_and_only_linked_channels(self):
        class FakeTextChannel:
            def __init__(self, guild, category, channel_id, name, topic, slowmode_delay, overwrites):
                self.guild = guild
                self.id = channel_id
                self.name = name
                self.topic = topic
                self.slowmode_delay = slowmode_delay
                self.overwrites = overwrites
                self.category_id = category.id

            async def edit(self, **edits):
                for key, value in edits.items():
                    if key == "category":
                        self.category_id = value.id
                    else:
                        setattr(self, key, value)
                return self

        class FakeCategory:
            def __init__(self, guild, category_id, name, overwrites):
                self.guild = guild
                self.id = category_id
                self.name = name
                self.overwrites = overwrites
                self.text_channels = []

            @property
            def channels(self):
                return list(self.text_channels)

            async def edit(self, **edits):
                for key, value in edits.items():
                    setattr(self, key, value)
                return self

            async def create_text_channel(
                self, name, *, topic, slowmode_delay, overwrites, reason,
            ):
                channel = FakeTextChannel(
                    self.guild, self, self.guild.next_channel_id, name, topic,
                    slowmode_delay, overwrites,
                )
                self.guild.next_channel_id += 1
                self.text_channels.append(channel)
                self.guild.text_channels.append(channel)
                return channel

        class FakeGuild:
            def __init__(self):
                self.id = self.__class__.GUILD_ID
                self.categories = []
                self.text_channels = []
                self.members = {}
                self.next_channel_id = 90000680

            async def create_category(self, name, *, overwrites, reason):
                category = FakeCategory(self, 90000670 + len(self.categories), name, overwrites)
                self.categories.append(category)
                return category

            def get_channel(self, channel_id):
                return next((
                    channel for channel in [*self.categories, *self.text_channels]
                    if channel.id == channel_id
                ), None)

            def get_member(self, user_id):
                return self.members.get(user_id)

        FakeGuild.GUILD_ID = self.GUILD_ID
        guild = FakeGuild()
        members = [
            SimpleNamespace(id=self.OWNER_ID, name="Pharaoh", display_name="Pharaoh"),
            SimpleNamespace(id=self.OWNER_ID + 1, name="Nile", display_name="Nile"),
        ]
        guild.members = {member.id: member for member in members}
        bot._db.executemany(
            "INSERT OR REPLACE INTO streamers(guild_id,user_id,platforms) VALUES(?,?,?)",
            [
                (self.GUILD_ID, self.OWNER_ID,
                 '{"facebook":"pharaoh-page","kick":"pharaoh-kick","youtube":"UCpharaoh"}'),
                (self.GUILD_ID, self.OWNER_ID + 1, '{"twitch":"nile-channel"}'),
            ],
        )
        bot._db.commit()

        async def exercise():
            with patch.object(bot.discord, "CategoryChannel", FakeCategory), patch.object(
                bot.discord, "TextChannel", FakeTextChannel,
            ), patch.object(bot, "stream_channel_ows", return_value={}), patch.object(
                bot, "_order_channels", new_callable=AsyncMock,
            ):
                first_errors = await bot._sync_streamer_platform_channels(
                    guild, self.OWNER_ID, members[0],
                )
                second_errors = await bot._sync_streamer_platform_channels(
                    guild, self.OWNER_ID + 1, members[1],
                )
            return first_errors, second_errors

        first_errors, second_errors = asyncio.run(exercise())

        self.assertEqual(first_errors, [])
        self.assertEqual(second_errors, [])
        self.assertEqual(len(guild.categories), 2)
        self.assertTrue(guild.categories[0].name.startswith(f"{C.CAT_STREAMS} — Pharaoh"))
        self.assertTrue(guild.categories[1].name.startswith(f"{C.CAT_STREAMS} — Nile"))
        self.assertNotEqual(guild.categories[0].id, guild.categories[1].id)
        first_names = {channel.name for channel in guild.categories[0].text_channels}
        second_names = {channel.name for channel in guild.categories[1].text_channels}
        self.assertEqual(first_names, {
            "🔴・youtube-live", "📼・youtube-videos", "🔵・facebook-live", "🟢・kick-live",
        })
        self.assertEqual(second_names, {"🟣・twitch-live"})
        stored_categories = bot._db.execute(
            "SELECT category_id FROM streamers WHERE guild_id=? ORDER BY user_id",
            (self.GUILD_ID,),
        ).fetchall()
        self.assertEqual([row[0] for row in stored_categories], [90000670, 90000671])

    def test_ambiguous_retirement_is_fenced_without_automatic_retry(self):
        class FakeTextChannel:
            def __init__(self, channel_id, category_id):
                self.id = channel_id
                self.category_id = category_id

        class FakeCategory:
            def __init__(self, category_id, name):
                self.id = category_id
                self.name = name
                self.overwrites = {}
                self.text_channels = []

            @property
            def channels(self):
                return list(self.text_channels)

        class FakeGuild:
            def __init__(self, category, channel):
                self.id = self.__class__.GUILD_ID
                self.categories = [category]
                self.text_channels = [channel]
                self._channels = {category.id: category, channel.id: channel}

            def get_channel(self, channel_id):
                return self._channels.get(channel_id)

            def get_member(self, user_id):
                return member if user_id == self.__class__.OWNER_ID else None

        FakeGuild.GUILD_ID = self.GUILD_ID
        FakeGuild.OWNER_ID = self.OWNER_ID
        category_id = 90000672
        channel_id = 90000673
        member = SimpleNamespace(
            id=self.OWNER_ID, name="Pharaoh", display_name="Pharaoh",
        )
        category = FakeCategory(
            category_id, bot._creator_category_name(member, self.OWNER_ID),
        )
        channel = FakeTextChannel(channel_id, category_id)
        category.text_channels.append(channel)
        guild = FakeGuild(category, channel)
        bot._db.execute(
            "INSERT OR REPLACE INTO streamers(guild_id,user_id,platforms,category_id) "
            "VALUES(?,?,?,?)",
            (self.GUILD_ID, self.OWNER_ID, "{}", category_id),
        )
        bot._db.execute(
            "INSERT OR REPLACE INTO streamer_channels "
            "(guild_id,user_id,platform,kind,channel_id,active) VALUES(?,?,?,'live',?,0)",
            (self.GUILD_ID, self.OWNER_ID, "twitch", channel_id),
        )
        bot._db.commit()
        attempts = []

        async def archive_once_failing(_guild, _channel, _user_id, _platform, _kind, errors):
            attempts.append(channel_id)
            if len(attempts) == 1:
                errors.append("simulated archive permission failure")
                return False
            return True

        async def exercise():
            with patch.object(bot.discord, "CategoryChannel", FakeCategory), patch.object(
                bot.discord, "TextChannel", FakeTextChannel,
            ), patch.object(bot, "stream_channel_ows", return_value={}), patch.object(
                bot, "_archive_streamer_channel", side_effect=archive_once_failing,
            ), patch.object(bot, "_STREAMER_AUTO_ARCHIVE_ENABLED", True), patch.object(
                bot, "_order_channels", new_callable=AsyncMock):
                first = await bot._sync_streamer_platform_channels(
                    guild, self.OWNER_ID, member,
                )
                second = await bot._sync_streamer_platform_channels(
                    guild, self.OWNER_ID, member,
                )
            return first, second

        first_errors, second_errors = asyncio.run(exercise())

        self.assertEqual(attempts, [channel_id])
        self.assertTrue(any("simulated archive permission failure" in error
                            for error in first_errors))
        self.assertTrue(any("تعارض" in error for error in second_errors))
        active = bot._db.execute(
            "SELECT active FROM streamer_channels WHERE guild_id=? AND user_id=? "
            "AND platform='twitch' AND kind='live'",
            (self.GUILD_ID, self.OWNER_ID),
        ).fetchone()[0]
        self.assertEqual(active, 0)

    def test_creator_category_ids_drive_ordering_without_a_global_parent_category(self):
        class FakeCategory:
            def __init__(self, category_id):
                self.id = category_id

        categories = {
            90000661: FakeCategory(90000661),
            90000662: FakeCategory(90000662),
        }
        bot._db.executemany(
            "INSERT OR REPLACE INTO streamers(guild_id,user_id,category_id) VALUES(?,?,?)",
            [
                (self.GUILD_ID, self.OWNER_ID, 90000661),
                (self.GUILD_ID, self.OWNER_ID + 1, 90000662),
            ],
        )
        bot._db.commit()
        guild = SimpleNamespace(
            id=self.GUILD_ID,
            get_channel=categories.get,
            default_role=object(),
        )

        with patch.object(bot.discord, "CategoryChannel", FakeCategory), patch.object(
            bot, "staff_ows", return_value={},
        ), patch.object(bot, "panel_staff_ows", return_value={}), patch.object(
            bot, "verified_ows", return_value={},
        ):
            registered = bot._streamer_categories_for_guild(guild)
            fixed_category_specs = bot._setup_category_overwrites(guild)

        self.assertEqual([category.id for category in registered], [90000661, 90000662])
        self.assertNotIn(C.CAT_STREAMS, fixed_category_specs)


class StreamerControlsPrivacyTests(unittest.TestCase):
    GUILD_ID = 90000501
    OWNER_ID = 90000502
    OTHER_STREAMER_ID = 90000503
    CHANNEL_ID = 90000504
    OTHER_CHANNEL_ID = 90000505

    def tearDown(self):
        bot._db.execute("DELETE FROM streamers WHERE guild_id=?", (self.GUILD_ID,))
        bot._db.commit()
        for uid in (self.OWNER_ID, self.OTHER_STREAMER_ID):
            for platform in ("youtube", "twitch", "kick", "tiktok", "facebook"):
                bot.STREAM_DUE.pop((self.GUILD_ID, uid, platform), None)
                bot.STREAM_FAILS.pop((self.GUILD_ID, uid, platform), None)

    def test_streamer_channel_controls_are_bound_to_its_owner(self):
        bot._db.execute(
            "INSERT OR REPLACE INTO streamers(guild_id,user_id,ch_live,platforms) VALUES(?,?,?,?)",
            (self.GUILD_ID, self.OWNER_ID, self.CHANNEL_ID, '{"youtube":"owner-channel"}'),
        )
        # The other user is also a registered streamer, but owns a different channel.
        bot._db.execute(
            "INSERT OR REPLACE INTO streamers(guild_id,user_id,ch_live,platforms) VALUES(?,?,?,?)",
            (self.GUILD_ID, self.OTHER_STREAMER_ID, self.OTHER_CHANNEL_ID, '{"twitch":"other"}'),
        )
        bot._db.commit()

        responses = []

        class Response:
            async def send_message(_self, *args, **kwargs):
                responses.append((args, kwargs))

        view = bot.StreamerLiveButtonView()
        controls = {
            item.custom_id: item for item in view.children
            if item.custom_id in {
                "streamer_go_live_btn", "streamer_connect_btn", "streamer_status_btn",
                "streamer_disconnect_btn", "streamer_preview_btn", "streamer_theme_btn",
            }
        }
        self.assertEqual(len(controls), 6)
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=self.GUILD_ID),
            guild_id=self.GUILD_ID,
            channel=SimpleNamespace(id=self.CHANNEL_ID),
            user=SimpleNamespace(id=self.OTHER_STREAMER_ID),
            response=Response(),
        )

        for custom_id, button in controls.items():
            with self.subTest(custom_id=custom_id):
                before = len(responses)
                asyncio.run(button.callback(interaction))
                self.assertEqual(len(responses), before + 1)
                args, kwargs = responses[-1]
                self.assertTrue(kwargs.get("ephemeral"))
                self.assertIn("صانع المحتوى", args[0])

    def test_disconnect_clears_only_the_selected_platform_state(self):
        bot._db.execute(
            "INSERT OR REPLACE INTO streamers "
            "(guild_id,user_id,platforms,is_live,auto_live,live_platform,last_video_id) "
            "VALUES(?,?,?,?,?,?,?)",
            (self.GUILD_ID, self.OWNER_ID,
             '{"youtube":"owner-channel","twitch":"owner-twitch"}',
             1, 1, "youtube", "video-123"),
        )
        bot._db.commit()
        key = (self.GUILD_ID, self.OWNER_ID, "youtube")
        bot.STREAM_DUE[key] = time.time()
        bot.STREAM_FAILS[key] = 2

        result = bot._disconnect_streamer_platform(self.GUILD_ID, self.OWNER_ID, "youtube")
        row = bot._db.execute(
            "SELECT platforms,is_live,auto_live,live_platform,last_video_id "
            "FROM streamers WHERE guild_id=? AND user_id=?",
            (self.GUILD_ID, self.OWNER_ID),
        ).fetchone()

        self.assertIn("تم فصل", result)
        self.assertEqual(bot.json.loads(row[0]), {"twitch": "owner-twitch"})
        self.assertEqual(row[1:4], (0, 0, None))
        self.assertIsNone(row[4])
        self.assertNotIn(key, bot.STREAM_DUE)
        self.assertNotIn(key, bot.STREAM_FAILS)


class TrustedStaffRoleTests(unittest.TestCase):
    GUILD_ID = 90000570
    OWNER_ID = 90000571

    def setUp(self):
        bot._db.execute("DELETE FROM trusted_staff_roles WHERE guild_id=?", (self.GUILD_ID,))
        bot._db.commit()

    def tearDown(self):
        bot._db.execute("DELETE FROM trusted_staff_roles WHERE guild_id=?", (self.GUILD_ID,))
        bot._db.commit()

    def _role(self, role_id, *, trusted_permissions=False):
        keys = next(
            permissions for name, _color, _hoist, permissions in C.STAFF_ROLE_DEFS
            if name == C.CO_FOUNDER_ROLE
        )
        permissions = (
            discord.Permissions(**{key: True for key in keys})
            if trusted_permissions else discord.Permissions.none()
        )
        class FakeRole:
            def __init__(self):
                self.id = role_id
                self.name = C.CO_FOUNDER_ROLE
                self.permissions = permissions

        return FakeRole()

    def _guild_and_member(self, roles):
        guild = SimpleNamespace(
            id=self.GUILD_ID,
            owner_id=self.OWNER_ID,
            roles=roles,
            get_role=lambda role_id: next(
                (role for role in roles if role.id == role_id), None
            ),
        )
        member = SimpleNamespace(
            id=self.OWNER_ID + 1,
            guild=guild,
            roles=list(roles),
            bot=False,
        )
        return guild, member

    def test_a_matching_name_alone_does_not_grant_staff_access_or_exemption(self):
        fake_role = self._role(self.OWNER_ID + 10)
        guild, member = self._guild_and_member([fake_role])

        self.assertEqual(bot.staff_level(member), 1)
        self.assertFalse(bot._is_exempt(guild, member))
        self.assertFalse(bot._is_trusted_staff_role(guild, fake_role))
        self.assertNotIn(fake_role, bot.staff_ows(guild, min_level=1))

    def test_bootstrap_trusts_only_a_unique_role_with_expected_permissions(self):
        official_role = self._role(self.OWNER_ID + 11, trusted_permissions=True)
        guild, member = self._guild_and_member([official_role])

        self.assertEqual(bot._bootstrap_trusted_staff_roles(guild), 1)
        self.assertEqual(bot.staff_level(member), C.STAFF_LEVELS[C.CO_FOUNDER_ROLE])
        self.assertTrue(bot._is_exempt(guild, member))
        self.assertTrue(bot._is_trusted_staff_role(guild, official_role))
        self.assertIn(official_role, bot.staff_ows(guild, min_level=4))

    def test_ambiguous_same_name_staff_roles_fail_closed(self):
        first = self._role(self.OWNER_ID + 12, trusted_permissions=True)
        second = self._role(self.OWNER_ID + 13, trusted_permissions=True)
        guild, member = self._guild_and_member([first, second])

        self.assertEqual(bot._bootstrap_trusted_staff_roles(guild), 0)
        self.assertEqual(bot.staff_level(member), 1)
        self.assertFalse(bot._is_exempt(guild, member))
        self.assertEqual(bot.staff_ows(guild, min_level=1), {})

    def test_startup_migration_removes_only_untrusted_staff_role_overwrites(self):
        official_role = self._role(self.OWNER_ID + 14, trusted_permissions=True)
        fake_role = self._role(self.OWNER_ID + 15)
        bot._register_trusted_staff_role(
            self.GUILD_ID, C.CO_FOUNDER_ROLE, official_role.id,
        )

        class Channel:
            id = 90000590
            name = "private-ops"

            def __init__(self):
                self.overwrites = {fake_role: "spoof", official_role: "trusted"}
                self.edits = []

            async def edit(self, **kwargs):
                self.edits.append(kwargs)
                self.overwrites = kwargs["overwrites"]

        channel = Channel()
        rule = SimpleNamespace(
            name="🛡️・منشن فيضاني",
            exempt_roles=[fake_role],
            edit=AsyncMock(),
        )
        guild, _member = self._guild_and_member([official_role, fake_role])
        guild.channels = [channel]
        guild.fetch_automod_rules = AsyncMock(return_value=[rule])

        errors = asyncio.run(bot._reconcile_untrusted_staff_access(guild))

        self.assertEqual(errors, [])
        self.assertEqual(channel.edits[0]["overwrites"], {official_role: "trusted"})
        rule.edit.assert_awaited_once()
        self.assertEqual(rule.edit.await_args.kwargs["exempt_roles"], [official_role])

    def test_untrusted_native_permissions_are_reported_without_editing_the_role(self):
        fake_role = self._role(self.OWNER_ID + 16)
        fake_role.permissions = discord.Permissions(administrator=True)
        fake_role.edit = AsyncMock()
        guild, _member = self._guild_and_member([fake_role])
        guild.channels = []
        guild.fetch_automod_rules = AsyncMock(return_value=[])

        errors = asyncio.run(bot._reconcile_untrusted_staff_access(guild))

        self.assertTrue(any(str(fake_role.id) in error and "Discord" in error for error in errors))
        fake_role.edit.assert_not_awaited()
        self.assertTrue(fake_role.permissions.administrator)

    def test_startup_and_setup_both_reconcile_untrusted_staff_access(self):
        ready_source = inspect.getsource(bot.on_ready)
        setup_source = inspect.getsource(bot.run_setup)
        self.assertIn("_reconcile_untrusted_staff_access(g)", ready_source)
        self.assertIn("_reconcile_untrusted_staff_access(guild)", setup_source)
        self.assertIn("_bootstrap_trusted_staff_roles(g)", ready_source)

    def test_role_grant_and_revoke_protect_trusted_staff_roles_by_id(self):
        for command in (bot.giverank_cmd, bot.takerank_cmd):
            with self.subTest(command=command.name):
                source = inspect.getsource(command.callback)
                self.assertIn("_is_trusted_staff_role(interaction.guild, r)", source)
                self.assertNotIn("rank.value in C.STAFF_LEVELS", source)


class ModerationAuthorizationTests(unittest.TestCase):
    def test_moderation_commands_reject_equal_or_higher_staff_targets(self):
        actor = SimpleNamespace(id=90000581, bot=False)
        target = SimpleNamespace(
            id=90000582, bot=False,
            edit=AsyncMock(), send=AsyncMock(), kick=AsyncMock(), ban=AsyncMock(),
        )
        responses = []

        class Response:
            async def send_message(_self, *args, **kwargs):
                responses.append((args, kwargs))

        interaction = SimpleNamespace(
            user=actor,
            guild_id=90000583,
            guild=SimpleNamespace(name="test guild"),
            response=Response(),
        )
        levels = {actor.id: 3, target.id: 3}
        with patch.object(bot, "staff_level", side_effect=lambda member: levels[member.id]):
            callbacks = (
                (bot.warn_cmd, (interaction, target, "test")),
                (bot.mute_cmd, (interaction, target, 5, "test")),
                (bot.unmute_cmd, (interaction, target)),
                (bot.kick_cmd, (interaction, target, "test")),
                (bot.ban_cmd, (interaction, target, "test")),
                (bot.clearwarn_cmd, (interaction, target, 0)),
            )
            for command, args in callbacks:
                asyncio.run(command.callback(*args))

        self.assertEqual(len(responses), len(callbacks))
        self.assertTrue(all(kwargs.get("ephemeral") for _args, kwargs in responses))
        target.edit.assert_not_awaited()
        target.send.assert_not_awaited()
        target.kick.assert_not_awaited()
        target.ban.assert_not_awaited()
        self.assertEqual(
            bot._db.execute(
                "SELECT COUNT(*) FROM warnings WHERE guild_id=? AND user_id=?",
                (interaction.guild_id, target.id),
            ).fetchone()[0],
            0,
        )


class PrivacyBoundaryTests(unittest.TestCase):
    GUILD_ID = 90000401
    OWNER_ID = 90000402
    OTHER_IDS = (90000403, 90000404)

    def tearDown(self):
        for table in ("xp", "xp_month", "xp_week"):
            bot._db.execute(f"DELETE FROM {table} WHERE guild_id=?", (self.GUILD_ID,))
        bot._db.commit()

    def test_personal_commands_do_not_accept_a_target_member(self):
        profile = bot.bot.tree.get_command("profile")
        squad = bot.bot.tree.get_command("squad")
        invites = bot.bot.tree.get_command("invites")
        for command in (profile, squad, invites):
            callback = getattr(command, "callback", command)
            self.assertEqual(tuple(inspect.signature(callback).parameters), ("interaction",))

    def test_leaderboard_returns_only_the_callers_rank_and_xp(self):
        other_id, another_id = self.OTHER_IDS
        bot._db.executemany(
            "INSERT OR REPLACE INTO xp(guild_id,user_id,xp) VALUES(?,?,?)",
            [
                (self.GUILD_ID, self.OWNER_ID, 1_200),
                (self.GUILD_ID, other_id, 5_000),
                (self.GUILD_ID, another_id, 800),
            ],
        )
        bot._db.commit()

        embed = bot._build_leaderboard_embed(self.GUILD_ID, "all", self.OWNER_ID)
        description = C._BIDI_CLEAN_RX.sub("", embed.description or "")

        self.assertIn("#2", description)
        self.assertIn("1,200 XP", description)
        self.assertNotIn(str(other_id), description)
        self.assertNotIn(str(another_id), description)
        self.assertNotIn("<@", description)
        self.assertIn("تخصك وحدك", description)

    def test_private_leaderboard_buttons_reject_other_users(self):
        view = bot.LeaderboardView(self.GUILD_ID, self.OWNER_ID)
        button = next(item for item in view.children if not item.disabled)
        responses = []
        edits = []

        class Response:
            async def send_message(_self, *args, **kwargs):
                responses.append((args, kwargs))

            async def edit_message(_self, **kwargs):
                edits.append(kwargs)

        interaction = SimpleNamespace(
            user=SimpleNamespace(id=self.OWNER_ID + 100),
            response=Response(),
        )
        asyncio.run(button.callback(interaction))

        self.assertTrue(responses[0][1]["ephemeral"])
        self.assertIn("خاصة بصاحب الطلب", responses[0][0][0])
        self.assertEqual(edits, [])

    def test_scheduled_session_public_post_hides_rsvp_member_names(self):
        attendee_ids = (self.OTHER_IDS[0], self.OTHER_IDS[1], self.OWNER_ID + 1)
        embed = F._session_embed(
            self.OWNER_ID, "Valorant", time.time(),
            [attendee_ids[0]], [attendee_ids[1], attendee_ids[2]],
        )
        description = embed.description or ""
        for member_id in attendee_ids:
            self.assertNotIn(str(member_id), description)
        self.assertIn("أسماء المشاركين لا تظهر", description)

    def test_staff_commands_have_discord_permission_gates_and_public_salute_is_disclosed(self):
        kick = bot.bot.tree.get_command("kick")
        ban = bot.bot.tree.get_command("ban")
        setup = bot.bot.tree.get_command("setup")
        clear = bot.bot.tree.get_command("clear")
        streamer_admin = bot.bot.tree.get_command("streamer-admin")
        self.assertTrue(kick.default_permissions.kick_members)
        self.assertTrue(ban.default_permissions.ban_members)
        self.assertTrue(setup.default_permissions.administrator)
        self.assertTrue(clear.default_permissions.manage_messages)
        self.assertFalse(clear.default_permissions.moderate_members)
        self.assertTrue(streamer_admin.default_permissions.kick_members)
        command_names = {command.name for command in bot.bot.tree.get_commands()}
        self.assertNotIn("live", command_names)
        self.assertNotIn("streamer", command_names)
        self.assertIn("creators", command_names)
        salute = bot.bot.tree.get_command("salute")
        self.assertIn("عامة", salute.description)
        self.assertIn("سينشر", F.SaluteReasonModal.reason_in.text)


class StreamerApplicationApprovalTests(unittest.IsolatedAsyncioTestCase):
    def test_pending_application_is_saved_separately_from_approved_streamers(self):
        guild_id = 987654321012345691
        user_id = 987654321012345692
        ticket_id = 987654321012345693
        bot._save_streamer_application(
            guild_id, user_id, ticket_id,
            {
                "channel_url": "https://kick.com/pendingtest",
                "followers": "250",
                "platforms": {"kick": "pendingtest"},
            },
        )

        pending = bot._db.execute(
            "SELECT status,platforms_json FROM streamer_applications "
            "WHERE guild_id=? AND user_id=? AND ticket_channel_id=?",
            (guild_id, user_id, ticket_id),
        ).fetchone()
        self.assertEqual(pending[0], "pending")
        self.assertEqual(json.loads(pending[1]), {"kick": "pendingtest"})
        self.assertFalse(bot._is_registered_streamer(guild_id, user_id))

    def test_closing_ticket_cancels_pending_application_for_safe_reapplication(self):
        guild_id = 987654321012345694
        user_id = 987654321012345695
        ticket_id = 987654321012345696
        bot._save_streamer_application(
            guild_id, user_id, ticket_id,
            {
                "channel_url": "https://tiktok.com/@canceltest",
                "followers": "20",
                "platforms": {"tiktok": "canceltest"},
            },
        )

        bot._cancel_pending_streamer_application(
            guild_id, user_id, ticket_id, reviewer_id=987654321012345697,
        )

        status = bot._db.execute(
            "SELECT status FROM streamer_applications WHERE ticket_channel_id=?",
            (ticket_id,),
        ).fetchone()[0]
        self.assertEqual(status, "cancelled")

    async def test_close_button_cancels_pending_request_before_deleting_ticket(self):
        guild_id = 987654321012345698
        user_id = 987654321012345699
        ticket_id = 987654321012345700
        bot._save_streamer_application(
            guild_id, user_id, ticket_id,
            {
                "channel_url": "https://facebook.com/closepending",
                "followers": "30",
                "platforms": {"facebook": "closepending"},
            },
        )

        class FakeMessageable:
            id = ticket_id
            name = "streamer-test"
            topic = f"ticket|{user_id}|streamer"

            async def history(self, **_kwargs):
                if False:
                    yield None

            async def delete(self, **_kwargs):
                return None

        channel = FakeMessageable()
        channel.delete = AsyncMock()
        member = SimpleNamespace(id=user_id, mention=f"<@{user_id}>")
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=guild_id, default_role=SimpleNamespace(id=901),
                                  get_member=lambda _uid: None),
            user=member,
            channel=channel,
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        close_button = next(
            item for item in bot.TicketCloseView().children
            if item.custom_id == "ticket_close"
        )

        from cogs import tickets as tickets_module
        with (
            patch.object(bot.discord.abc, "Messageable", FakeMessageable),
            patch.object(bot, "log_channel", new_callable=AsyncMock,
                         return_value=SimpleNamespace(send=AsyncMock())),
            patch.object(bot.asyncio, "sleep", new_callable=AsyncMock),
            patch.object(tickets_module, "freeze_ticket_writes",
                         new=AsyncMock(return_value={})),
        ):
            await close_button.callback(interaction)

        status = bot._db.execute(
            "SELECT status FROM streamer_applications WHERE ticket_channel_id=?",
            (ticket_id,),
        ).fetchone()[0]
        self.assertEqual(status, "cancelled")
        channel.delete.assert_awaited_once()

    async def test_streamer_transcript_failure_keeps_application_pending(self):
        guild_id, user_id, ticket_id = 987654321012345680, 987654321012345681, 987654321012345682
        bot._save_streamer_application(guild_id, user_id, ticket_id, {
            "channel_url": "https://facebook.com/example", "followers": "30",
            "platforms": {"facebook": "example"},
        })

        class FakeMessageable:
            id = ticket_id
            name = "streamer-test"
            topic = f"ticket|{user_id}|streamer"
            delete = AsyncMock()

            async def history(self, **_kwargs):
                if False:
                    yield None

        channel = FakeMessageable()
        member = SimpleNamespace(id=user_id, mention=f"<@{user_id}>")
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=guild_id, default_role=SimpleNamespace(id=901),
                                  get_member=lambda _uid: None),
            user=member, channel=channel,
            response=SimpleNamespace(send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()))
        close_button = next(item for item in bot.TicketCloseView().children
                            if item.custom_id == "ticket_close")
        from cogs import tickets as tickets_module
        with (patch.object(bot, "log_channel", new=AsyncMock(return_value=None)),
              patch.object(bot.asyncio, "sleep", new=AsyncMock()),
              patch.object(tickets_module, "freeze_ticket_writes",
                           new=AsyncMock(return_value={}))):
            await close_button.callback(interaction)
        status = bot._db.execute(
            "SELECT status FROM streamer_applications WHERE ticket_channel_id=?", (ticket_id,)).fetchone()[0]
        self.assertEqual(status, "pending")
        channel.delete.assert_not_awaited()
        self.assertIn("لم تُحذف القناة", interaction.followup.send.await_args.args[0])

    async def test_submission_does_not_register_creator_before_staff_approval(self):
        guild_id = 987654321012345678
        user_id = 987654321012345679
        bot._db.execute(
            "DELETE FROM streamers WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        )
        bot._db.commit()

        modal = bot.TicketStreamerModal()
        modal.channel_url.component._value = "https://youtube.com/@approvaltest"
        modal.followers.component._value = "1000"
        modal.platforms_url.component._value = "https://twitch.tv/approvaltest"
        interaction = SimpleNamespace(
            guild_id=guild_id,
            user=SimpleNamespace(id=user_id),
        )

        with patch.object(bot, "_create_ticket", new_callable=AsyncMock) as create_ticket:
            await modal.on_submit(interaction)

        self.assertFalse(bot._is_registered_streamer(guild_id, user_id))
        create_ticket.assert_awaited_once()
        self.assertIn("application_data", create_ticket.await_args.kwargs)

    async def test_accept_button_requires_a_pending_application_for_its_ticket(self):
        guild_id = 987654321012345678
        user_id = 987654321012345680

        class FakeTextChannel:
            id = 987654321012345681
            topic = f"ticket|{user_id}|streamer"

        response = SimpleNamespace(
            send_message=AsyncMock(),
            defer=AsyncMock(),
        )
        member = SimpleNamespace(roles=[], add_roles=AsyncMock())
        interaction = SimpleNamespace(
            guild=SimpleNamespace(
                id=guild_id,
                roles=[],
                get_member=lambda _user_id: member,
                get_role=lambda _role_id: None,
            ),
            guild_id=guild_id,
            user=SimpleNamespace(id=987654321012345682),
            channel=FakeTextChannel(),
            response=response,
            followup=SimpleNamespace(send=AsyncMock()),
        )

        with (
            patch.object(bot.discord, "TextChannel", FakeTextChannel),
            patch.object(bot, "staff_level", return_value=3),
            patch.object(bot, "create_streamer_hub", new_callable=AsyncMock) as create_hub,
        ):
            await bot._do_streamer_accept(interaction)

        create_hub.assert_not_awaited()
        response.send_message.assert_awaited_once()

    async def test_accept_button_cannot_approve_a_cancelled_application(self):
        guild_id = 987654321012345701
        user_id = 987654321012345702
        ticket_id = 987654321012345703
        bot._save_streamer_application(
            guild_id, user_id, ticket_id,
            {
                "channel_url": "https://youtube.com/@cancelledtest",
                "followers": "15",
                "platforms": {"youtube": "@cancelledtest"},
            },
        )
        bot._cancel_pending_streamer_application(
            guild_id, user_id, ticket_id, reviewer_id=987654321012345704,
        )

        class FakeTextChannel:
            id = ticket_id
            topic = f"ticket|{user_id}|streamer"

        response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        guild = SimpleNamespace(id=guild_id, get_member=lambda _user_id: SimpleNamespace())
        interaction = SimpleNamespace(
            guild=guild,
            user=SimpleNamespace(id=987654321012345705),
            channel=FakeTextChannel(),
            response=response,
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with (
            patch.object(bot.discord, "TextChannel", FakeTextChannel),
            patch.object(bot, "staff_level", return_value=3),
            patch.object(bot, "create_streamer_hub", new_callable=AsyncMock,
                         return_value="✅ تم اعتماد الصانع") as create_hub,
            patch.object(bot, "_sync_streamer_platform_channels", new_callable=AsyncMock,
                         return_value=[]),
            patch.object(bot, "refresh_streamer_select", new_callable=AsyncMock),
        ):
            await bot._do_streamer_accept(interaction)

        create_hub.assert_not_awaited()
        response.send_message.assert_awaited_once()

    def test_streamer_ticket_has_an_explicit_reject_button(self):
        view = bot.StreamerTicketCloseView()
        custom_ids = {item.custom_id for item in view.children}
        self.assertIn("ticket_st_reject", custom_ids)

    async def test_accepting_pending_application_registers_platforms_and_marks_approved(self):
        guild_id = 987654321012345683
        user_id = 987654321012345684
        ticket_id = 987654321012345685
        bot._save_streamer_application(
            guild_id, user_id, ticket_id,
            {
                "channel_url": "https://youtube.com/@approvedtest",
                "followers": "1000",
                "platforms": {"youtube": "@approvedtest", "twitch": "approvedtest"},
            },
        )

        class FakeTextChannel:
            id = ticket_id
            topic = f"ticket|{user_id}|streamer"

        member = SimpleNamespace(roles=[])
        guild = SimpleNamespace(
            id=guild_id,
            get_member=lambda _user_id: member,
        )
        interaction = SimpleNamespace(
            guild=guild,
            user=SimpleNamespace(id=987654321012345686),
            channel=FakeTextChannel(),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )

        with (
            patch.object(bot.discord, "TextChannel", FakeTextChannel),
            patch.object(bot, "staff_level", return_value=3),
            patch.object(bot, "create_streamer_hub", new_callable=AsyncMock,
                         return_value="✅ تم اعتماد الصانع") as create_hub,
            patch.object(bot, "_sync_streamer_platform_channels", new_callable=AsyncMock,
                         return_value=[]),
            patch.object(bot, "refresh_streamer_select", new_callable=AsyncMock),
        ):
            await bot._do_streamer_accept(interaction)

        app = bot._db.execute(
            "SELECT status FROM streamer_applications WHERE ticket_channel_id=?",
            (ticket_id,),
        ).fetchone()
        streamer = bot._db.execute(
            "SELECT platforms FROM streamers WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        ).fetchone()
        self.assertEqual(app[0], "approved")
        self.assertEqual(
            json.loads(streamer[0]),
            {"youtube": "@approvedtest", "twitch": "approvedtest"},
        )
        create_hub.assert_awaited_once()
        interaction.followup.send.assert_awaited_once()

    async def test_rejection_marks_pending_application_without_registering_creator(self):
        guild_id = 987654321012345687
        user_id = 987654321012345688
        ticket_id = 987654321012345689
        bot._save_streamer_application(
            guild_id, user_id, ticket_id,
            {
                "channel_url": "https://twitch.tv/rejecttest",
                "followers": "10",
                "platforms": {"twitch": "rejecttest"},
            },
        )

        class FakeTextChannel:
            id = ticket_id
            topic = f"ticket|{user_id}|streamer"

        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=guild_id),
            user=SimpleNamespace(id=987654321012345690),
            channel=FakeTextChannel(),
            response=SimpleNamespace(send_message=AsyncMock()),
        )

        with (
            patch.object(bot.discord, "TextChannel", FakeTextChannel),
            patch.object(bot, "staff_level", return_value=3),
        ):
            await bot._do_streamer_reject(interaction)

        app = bot._db.execute(
            "SELECT status FROM streamer_applications WHERE ticket_channel_id=?",
            (ticket_id,),
        ).fetchone()
        self.assertEqual(app[0], "rejected")
        self.assertFalse(bot._is_registered_streamer(guild_id, user_id))
        interaction.response.send_message.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
