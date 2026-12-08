"""ROB RUN channel copy and source links; checker stays inert without explicit gates."""
import unittest
from unittest.mock import patch

import discord
from discord.ext import commands

import config as C
from cogs import rob_run


def test_rob_run_category_is_named_run_adjacent_to_gaming_and_wired_to_setup_specs():
    assert C.CAT_ROB_RUN == "🏃 ┇ Run"
    assert C.LEGACY_CATEGORY_RENAMES["🚔 ┇ 𝗥𝗢𝗕 𝗥𝗨𝗡"] == C.CAT_ROB_RUN
    assert C.MAIN_CATEGORIES.index(C.CAT_GAMING) + 1 == C.MAIN_CATEGORIES.index(C.CAT_ROB_RUN)
    assert C.CAT_ROB_RUN in C.MAIN_CATEGORIES
    assert C.ROB_RUN_SYNC_INTERVAL_SECONDS == 12 * 60 * 60
    assert C.ROB_RUN_REQUEST_TIMEOUT_SECONDS == 20
    assert C.ROB_RUN_MAX_STALE_SECONDS == 24 * 60 * 60
    assert C.ROB_RUN_MAX_RESPONSE_BYTES == 512 * 1024
    text_channels = {
        C.ROB_RUN_START, C.ROB_RUN_COLLECTIONS, C.ROB_RUN_DATABASE,
        C.ROB_RUN_MAPS, C.ROB_RUN_UPDATES, C.ROB_RUN_CHAT,
    }
    assert len(text_channels) == 6
    assert text_channels <= set(C.CHANNEL_SPECS)
    assert text_channels - {C.ROB_RUN_CHAT} <= set(C.READONLY_CHANNELS)
    assert C.ROB_RUN_VOICE not in text_channels


def test_all_source_links_are_https_and_stay_on_reviewed_hosts():
    urls = [value for value in vars(rob_run).values()
            if isinstance(value, str) and value.startswith("https://")]
    assert urls
    for url in urls:
        assert url.startswith(("https://metaforge.app/",))
        assert "@" not in url
        assert "#" not in url


def test_channel_panels_are_unique_bounded_and_do_not_hotlink_images():
    specs = rob_run.panel_specs()
    channels = [row[0] for row in specs]
    keys = [row[1] for row in specs]
    assert len(channels) == len(set(channels)) == len(specs)
    assert len(keys) == len(set(keys)) == len(specs)
    for channel, key, factory, view_factory in specs:
        assert channel in C.READONLY_CHANNELS
        assert key.startswith("rob_run_")
        embed = factory()
        assert embed.title and len(embed.title) <= 256
        assert embed.description and len(embed.description) <= 4096
        assert embed.image.url is None
        assert embed.thumbnail.url is None
        view = view_factory()
        assert view.timeout is None
        assert view.children
        assert all(child.style == rob_run.discord.ButtonStyle.link for child in view.children)
        assert all(child.url.startswith("https://metaforge.app/") for child in view.children)


def test_bot_guide_panel_contract_keeps_rob_run_specs_as_four_tuples():
    import bot

    specs = bot._get_guide_panel_specs()
    assert specs
    assert all(len(spec) == 4 for spec in specs)
    keys = {key for _channel, key, _factory, _view in specs}
    assert {"rob_run_start", "rob_run_collections", "rob_run_database", "rob_run_maps",
            "rob_run_updates"} <= keys


def test_update_panel_documents_on_demand_api_cache_and_background_sync_gate():
    embed = rob_run.updates_embed()
    content = f"{embed.title}\n{embed.description}\n" + "\n".join(
        f"{field.name}\n{field.value}" for field in embed.fields
    )
    content = C._BIDI_CLEAN_RX.sub("", content)
    assert "15" in content and "20" in content
    assert "12" in content and "5" in content
    assert "تظل متوقفة" in content
    assert "لا يوجد polling دوري" in content
    assert rob_run.METAFORGE_TERMS in content
    assert rob_run.rob_run_api.API_DOCS_URL in content


def test_slash_group_exposes_navigation_status_and_reviewer_decisions():
    names = {command.name for command in rob_run.RobRun.rob.commands}
    assert names == {"sources", "api", "collections", "database", "maps", "sync", "review"}
    collections = rob_run.RobRun.rob.get_command("collections")
    assert [(parameter.name, parameter.required) for parameter in collections.parameters] == [("search", False)]
    api = rob_run.RobRun.rob.get_command("api")
    assert {parameter.name for parameter in api.parameters} == {
        "endpoint", "search", "region", "server_id",
    }
    assert api.parameters[0].required is True
    assert {choice.value for choice in api.parameters[0].choices} == {
        "players", "servers", "server-history", "items", "weapons", "heists", "shipments", "realm",
    }
    review = rob_run.RobRun.rob.get_command("review")
    assert review.default_permissions.ban_members is True


class RobRunCogRegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cog_registers_the_group_without_network_or_migrations(self):
        client = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        try:
            with patch("cogs.rob_run.rob_run_sync.source_configuration_status",
                       return_value=(None, "paused_disabled")) as status:
                await client.add_cog(rob_run.RobRun())
                status.assert_called_once_with()
            group = client.tree.get_command("rob")
            self.assertIsInstance(group, discord.app_commands.Group)
            self.assertEqual({command.name for command in group.commands},
                             {"sources", "api", "collections", "database", "maps", "sync", "review"})
        finally:
            await client.close()
