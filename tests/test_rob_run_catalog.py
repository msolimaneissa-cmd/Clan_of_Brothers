"""Offline ROB RUN collection snapshot and Discord browsing contract."""
import discord

from cogs import rob_run
from rob_run_catalog import (
    COLLECTIONS,
    EXPECTED_COLLECTION_COUNT,
    MISSING_COLLECTIONS,
    Collection,
    ItemNeed,
    search_collections,
    validate_catalog,
)


def test_snapshot_is_explicitly_partial_and_retains_source_provenance():
    assert len(COLLECTIONS) == 31
    assert EXPECTED_COLLECTION_COUNT == 34
    assert MISSING_COLLECTIONS == ("Field Ration", "SUGI Earrings", "MAFFI Earrings")
    assert len({row.key for row in COLLECTIONS}) == len(COLLECTIONS)
    assert sum(row.crate_value == 500_000 for row in COLLECTIONS) == 10
    assert sum(row.crate_value == 150_000 for row in COLLECTIONS) == 10
    assert sum(row.crate_value == 50_000 for row in COLLECTIONS) == 11
    assert all(row.gain == row.crate_value - row.items_sell_for for row in COLLECTIONS)
    validate_catalog()


def test_catalog_search_matches_titles_items_and_unicode_casefolding():
    assert len(search_collections()) == len(COLLECTIONS)
    assert search_collections("  ") == COLLECTIONS
    assert [row.key for row in search_collections("HIGH-PRECISION")] == ["high-precision-stove"]
    medication_matches = search_collections("medications")
    assert {row.key for row in medication_matches} == {"vial-supplements", "thermometer-illegal-drug"}
    assert search_collections("not a ROB RUN item") == ()


def test_catalog_rejects_duplicate_keys_bad_quantities_and_wrong_types():
    valid = Collection("one", "One", (ItemNeed("Item", 2),), 10, "Crate", 20)
    validate_catalog((valid,))
    for rows in (
        (valid, valid),
        (Collection("bad", "Bad", (ItemNeed("Item", True),), 10, "Crate", 20),),
        (Collection("bad", "Bad", (ItemNeed("Item"),), True, "Crate", 20),),
    ):
        try:
            validate_catalog(rows)
        except ValueError:
            pass
        else:
            raise AssertionError("Invalid collection data must fail closed")


def test_local_collection_command_embeds_bound_each_page_and_link_back_to_source():
    view = rob_run.RobRunCollectionsView(123, COLLECTIONS)
    assert view.timeout == 300
    assert len(view.collection_select.options) == rob_run.RobRunCollectionsView.PAGE_SIZE
    assert len(view.children) <= 5
    assert all(
        child.url.startswith("https://metaforge.app/")
        for child in view.children
        if isinstance(child, discord.ui.Button) and child.style == discord.ButtonStyle.link
    )

    embed = rob_run.collections_catalog_embed(COLLECTIONS, page=0, query=None)
    assert embed.image.url is None and embed.thumbnail.url is None
    assert len(embed.fields) == rob_run.RobRunCollectionsView.PAGE_SIZE
    assert "1/4" in embed.description
    assert "غير حيّة" in embed.description
    assert any("Nightfall Collectible Knife" in field.name for field in embed.fields)
    assert len(embed.fields) <= 25
    assert all(len(field.name) <= 256 and len(field.value) <= 1024 for field in embed.fields)
    assert (len(embed.title) + len(embed.description)
            + sum(len(field.name) + len(field.value) for field in embed.fields) <= 6000)

    detail = rob_run.collection_detail_embed(COLLECTIONS[0])
    assert any("SkyDragon Lighter" in field.value for field in detail.fields)
    assert any("500,000" in field.value for field in detail.fields)
    assert all(len(field.name) <= 256 and len(field.value) <= 1024 for field in detail.fields)


def test_collection_browser_displays_missing_rows_and_staleness_caveat():
    embed = rob_run.collections_embed()
    content = "\n".join([embed.title, embed.description] + [field.value for field in embed.fields])
    assert "31" in content and "34" in content
    for missing in MISSING_COLLECTIONS:
        assert missing in content
    assert "غير متصلة بالمصدر الحي" in content
