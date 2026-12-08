"""ROB RUN approval edits existing tracked cards only; ambiguous results stay reviewable."""
import asyncio
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import discord

import config as C
import rob_run_state
import rob_run_sync
from cogs import rob_run


_MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "phase17_rob_run_sync.sql"
_GUILD_ID = 123456789012345678
_BOT_ID = 987654321098765432
_REVIEWER_ID = 456


def _feed(version):
    sections = []
    for section in rob_run_state.SECTIONS:
        title = f"{section.title()} v{version}"
        content = f"Entry: {version}\nValue: ${version * 10}\nLocation: zone {version}"
        source_url = f"https://docs.example.org/rob-run/{section}"
        canonical = json.dumps(
            {"id": section, "title": title, "content": content, "source_url": source_url},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        sections.append({
            "section": section, "title": title, "content_text": content, "source_url": source_url,
            "content_hash": hashlib.sha256(canonical).hexdigest(),
        })
    feed_canonical = json.dumps(
        [{"section": row["section"], "content_hash": row["content_hash"]} for row in sorted(sections, key=lambda r: r["section"])],
        ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("ascii")
    return sections, hashlib.sha256(feed_canonical).hexdigest()


def _apply(db, source, version, now):
    sections, feed_hash = _feed(version)
    rob_run_state.begin_attempt(db, _GUILD_ID, source.fingerprint, now=now)
    return rob_run_state.apply_feed(
        db, _GUILD_ID, source.fingerprint, sections, now=now,
        generated_at=now, feed_hash=feed_hash,
    )


class _TrackedMessage:
    def __init__(self, message_id, embed, *, fail_once=False):
        self.id = message_id
        self.embeds = [embed]
        self.author = SimpleNamespace(id=_BOT_ID)
        self.edits = 0
        self.fail_once = fail_once

    async def edit(self, *, embed, allowed_mentions):
        assert allowed_mentions.everyone is False
        assert allowed_mentions.users is False
        assert allowed_mentions.roles is False
        assert allowed_mentions.replied_user is False
        self.edits += 1
        if self.fail_once:
            self.fail_once = False
            raise discord.HTTPException(response=SimpleNamespace(status=503, reason="synthetic"), message="temporary")
        self.embeds = [embed]
        return self


class _TrackedChannel:
    def __init__(self, channel_id, name, message):
        self.id = channel_id
        self.name = name
        self._message = message
        self.send_calls = 0

    def permissions_for(self, _member):
        return SimpleNamespace(view_channel=True, read_message_history=True,
                               send_messages=True, embed_links=True)

    async def fetch_message(self, message_id):
        assert message_id == self._message.id
        return self._message

    async def send(self, **_kwargs):
        self.send_calls += 1
        raise AssertionError("ROB RUN review must never send a duplicate message")


def _marked_embed(embed, key):
    embed = discord.Embed.from_dict(embed.to_dict())
    footer = embed.footer.text or ""
    embed.set_footer(text=footer + "\nCB-PANEL:v1:" + key)
    return embed


def _panels(tmp_path, *, fail_updates_once=False):
    db = str(tmp_path / "rob-run-delivery.sqlite")
    with sqlite3.connect(db) as conn:
        conn.executescript(_MIGRATION.read_text(encoding="utf-8"))
    section_message = _TrackedMessage(
        1001, _marked_embed(rob_run.collections_embed(), "rob_run_collections"))
    updates_message = _TrackedMessage(
        1002, _marked_embed(rob_run.updates_embed(), "rob_run_updates"),
        fail_once=fail_updates_once,
    )
    section_channel = _TrackedChannel(501, C.ROB_RUN_COLLECTIONS, section_message)
    updates_channel = _TrackedChannel(502, C.ROB_RUN_UPDATES, updates_message)
    guild = SimpleNamespace(
        id=_GUILD_ID, me=object(), text_channels=[section_channel, updates_channel],
    )
    bot_client = SimpleNamespace(user=SimpleNamespace(id=_BOT_ID))
    cfg = {
        "panels": {
            "rob_run_collections": {"ch": section_channel.id, "msg": section_message.id},
            "rob_run_updates": {"ch": updates_channel.id, "msg": updates_message.id},
        }
    }
    cog = rob_run.RobRun(bot_instance=bot_client, get_cfg=lambda _guild_id: cfg, staff_level=lambda _member: 4)
    return db, guild, cog, section_channel, section_message, updates_channel, updates_message


def _approve_initial_collection(db, source, guild, cog):
    review = next(row for row in rob_run_state.list_reviews(db, _GUILD_ID, limit=10)
                  if row["section"] == "collections")
    with (patch.object(C, "DB_FILE", db),
          patch.object(C, "ROB_RUN_SOURCE_HOST", "api.example.org"),
          patch.object(C, "ROB_RUN_SOURCE_LINK_HOST", "docs.example.org"),
          patch.object(rob_run_sync, "source_configuration_status", return_value=(source, "ready"))):
        asyncio.run(cog._approve_review(guild, review["review_id"], _REVIEWER_ID))
    return review


def _prepare_change(db, source, guild, cog):
    now = time.time()
    _apply(db, source, 1, now)
    _approve_initial_collection(db, source, guild, cog)
    _apply(db, source, 2, now + 1)
    review = next(row for row in rob_run_state.list_reviews(db, _GUILD_ID, limit=10)
                  if row["section"] == "collections")
    return review


def test_approval_edits_only_the_tracked_cards_and_commits_after_both_edits(tmp_path):
    db, guild, cog, section_channel, section_message, updates_channel, updates_message = _panels(tmp_path)
    source = rob_run_sync.load_source_config(
        enabled=True, authorized=True, endpoint="https://api.example.org/v1/feed",
        host="api.example.org", link_host="docs.example.org",
    )
    review = _prepare_change(db, source, guild, cog)
    with (patch.object(C, "DB_FILE", db),
          patch.object(C, "ROB_RUN_SOURCE_HOST", "api.example.org"),
          patch.object(C, "ROB_RUN_SOURCE_LINK_HOST", "docs.example.org"),
          patch.object(rob_run_sync, "source_configuration_status", return_value=(source, "ready"))):
        asyncio.run(cog._approve_review(guild, review["review_id"], _REVIEWER_ID))
        snapshot = rob_run_state.get_snapshot(db, _GUILD_ID, "collections")
    assert "Entry: 2" in snapshot["content_text"]
    assert snapshot["approved_by"] == _REVIEWER_ID
    assert (section_message.edits, updates_message.edits) == (2, 1)
    assert section_channel.send_calls == updates_channel.send_calls == 0
    assert rob_run_state.get_review(db, _GUILD_ID, review["review_id"])["state"] == "approved"
    assert "Entry: 2" in section_message.embeds[0].fields[-1].value


def test_partial_discord_edit_stays_unknown_then_reject_restores_the_approved_card(tmp_path):
    db, guild, cog, section_channel, section_message, updates_channel, updates_message = _panels(
        tmp_path, fail_updates_once=True)
    source = rob_run_sync.load_source_config(
        enabled=True, authorized=True, endpoint="https://api.example.org/v1/feed",
        host="api.example.org", link_host="docs.example.org",
    )
    review = _prepare_change(db, source, guild, cog)
    original = rob_run_state.get_snapshot(db, _GUILD_ID, "collections")
    with (patch.object(C, "DB_FILE", db),
          patch.object(C, "ROB_RUN_SOURCE_HOST", "api.example.org"),
          patch.object(C, "ROB_RUN_SOURCE_LINK_HOST", "docs.example.org"),
          patch.object(rob_run_sync, "source_configuration_status", return_value=(source, "ready"))):
        try:
            asyncio.run(cog._approve_review(guild, review["review_id"], _REVIEWER_ID))
        except discord.HTTPException:
            pass
        else:
            raise AssertionError("Synthetic update-card failure must be surfaced")
        pending = rob_run_state.get_review(db, _GUILD_ID, review["review_id"])
        assert pending["delivery_state"] == "unknown"
        assert rob_run_state.get_snapshot(db, _GUILD_ID, "collections") == original
        asyncio.run(cog._reject_review(guild, review["review_id"], _REVIEWER_ID, retry_unknown=True))
        rejected = rob_run_state.get_review(db, _GUILD_ID, review["review_id"])
    assert rejected["state"] == "rejected"
    assert rejected["delivery_state"] == "complete"
    restored_source = next(
        field for field in section_message.embeds[0].fields if field.name == rob_run._SOURCE_FIELD)
    assert "Entry: 1" in restored_source.value
    assert not any(field.name == rob_run._UPDATE_FIELD for field in updates_message.embeds[0].fields)
    assert section_channel.send_calls == updates_channel.send_calls == 0


def test_partial_edit_after_approval_restores_last_approved_source_and_history(tmp_path):
    db, guild, cog, _section_channel, section_message, _updates_channel, updates_message = _panels(tmp_path)
    source = rob_run_sync.load_source_config(
        enabled=True, authorized=True, endpoint="https://api.example.org/v1/feed",
        host="api.example.org", link_host="docs.example.org",
    )
    now = time.time()
    _apply(db, source, 1, now)
    _approve_initial_collection(db, source, guild, cog)
    _apply(db, source, 2, now + 1)
    first = next(row for row in rob_run_state.list_reviews(db, _GUILD_ID, limit=10)
                 if row["section"] == "collections")
    with (patch.object(C, "DB_FILE", db),
          patch.object(C, "ROB_RUN_SOURCE_HOST", "api.example.org"),
          patch.object(C, "ROB_RUN_SOURCE_LINK_HOST", "docs.example.org"),
          patch.object(rob_run_sync, "source_configuration_status", return_value=(source, "ready"))):
        asyncio.run(cog._approve_review(guild, first["review_id"], _REVIEWER_ID))
        approved = rob_run_state.get_snapshot(db, _GUILD_ID, "collections")
        _apply(db, source, 3, now + 2)
        second = next(row for row in rob_run_state.list_reviews(db, _GUILD_ID)
                      if row["section"] == "collections")
        updates_message.fail_once = True
        try:
            asyncio.run(cog._approve_review(guild, second["review_id"], _REVIEWER_ID))
        except discord.HTTPException:
            pass
        else:
            raise AssertionError("Synthetic update-card failure must be surfaced")
        asyncio.run(cog._reject_review(guild, second["review_id"], _REVIEWER_ID, retry_unknown=True))
        restored = rob_run_state.get_snapshot(db, _GUILD_ID, "collections")

    assert restored == approved
    source_field = next(field for field in section_message.embeds[0].fields
                        if field.name == rob_run._SOURCE_FIELD)
    assert "Entry: 2" in source_field.value
    update_field = next(field for field in updates_message.embeds[0].fields
                        if field.name == rob_run._UPDATE_FIELD)
    assert "Entry: 2" in update_field.value
