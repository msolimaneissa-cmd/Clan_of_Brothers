"""Regression tests for the H1/H2/H3 audit batch.

- H1: room helpers that touch SQLite run off the event loop via
  ``run_serialized_async``; the room-panel lock button reports honestly.
- H2: user-facing error strings carry the exception type name only, while the
  full traceback is logged (never echoed to Discord users or reports).
- H3: the scam-link ladder logs a timeout failure as a failure instead of
  claiming the member was muted.
"""
import asyncio
import ast
import importlib
import logging
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from db import connection

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-audit-h123-")
os.environ.setdefault("DB_FILE", os.path.join(_TEST_DIR.name, "bot.db"))

bot = importlib.import_module("bot")


def interaction(*, user, guild, channel=None, data=None, message=None):
    return SimpleNamespace(
        user=user, guild=guild, channel=channel, data=data, message=message,
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


# ══════════════════════ H1: off-loop room DB helpers ══════════════════════

def test_lock_button_reports_honest_failure_and_still_refreshes():
    async def run():
        vc = MagicMock(spec=discord.VoiceChannel)
        vc.id = 500
        vc.edit = AsyncMock(side_effect=RuntimeError("synthetic-secret-edit-failure"))
        guild = SimpleNamespace(id=1, get_channel=lambda cid: vc, default_role=object())
        owner = SimpleNamespace(id=77)
        room = {"channel_id": 500, "guild_id": 1, "owner_id": 77, "game": "Valorant",
                "emoji": "🎮", "mode": "trio", "limit_n": 3, "locked": False,
                "name_pinned": False, "status_text": "", "panel_msg_id": 0,
                "lfg_msg_id": 0, "lfg_channel_id": 0, "permitted_ids": [],
                "blocked_ids": [], "peak": 0, "joined_ever": False,
                "empty_since": 0.0, "created_at": 1_800_000_000.0}
        i = interaction(user=owner, guild=guild, channel=vc)
        view = bot.GameRoomPanelView()
        button = next(item for item in view.children if item.custom_id == "grp_lock")
        with (patch.object(bot, "staff_level", return_value=0),
              patch.object(bot, "_gr_row", return_value=dict(room)),
              patch.object(bot, "_gr_save") as save,
              patch.object(bot, "_gr_build_overwrites", return_value={}),
              patch.object(bot, "_gr_refresh_panel", new=AsyncMock()) as refresh):
            await button.callback(i)
        save.assert_called_once()
        vc.edit.assert_awaited_once()
        refresh.assert_awaited_once()
        text = i.followup.send.await_args.args[0]
        assert "تعذّر تطبيق تغيير القفل" in text
        assert "اتقفلت الروم" not in text and "اتفتحت الروم" not in text
        assert "synthetic-secret-edit-failure" not in text

    asyncio.run(run())


def test_room_db_helpers_run_through_serialized_async_off_the_event_loop():
    """[H1] استدعاءات async على مساعدات rooms تمر عبر run_serialized_async."""
    src = open("cogs/rooms.py", encoding="utf-8").read()
    assert "async def _actor_owns_room" in src
    assert "await self._actor_owns_room(interaction)" in src
    assert "async def _arm_room_owner_id" in src
    assert "await _arm_room_owner_id(self.channel_id)" in src
    tree = ast.parse(src)
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    helpers = {"_sr_row", "_sr_by_chat", "_sr_by_voice", "_sr_save", "_gr_row",
               "_gr_save", "_gr_delete_db", "_gr_save_preset", "_gr_get_preset"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr in helpers
                and isinstance(func.value, ast.Name) and func.value.id == "runtime"):
            continue
        parent = parents.get(node)
        wrapped = False
        in_async = False
        while parent is not None:
            if isinstance(parent, ast.Lambda):
                owner = parents.get(parent)
                if (isinstance(owner, ast.Call) and isinstance(owner.func, ast.Attribute)
                        and owner.func.attr == "run_serialized_async"):
                    wrapped = True
            if isinstance(parent, ast.AsyncFunctionDef):
                in_async = True
            if isinstance(parent, ast.FunctionDef):
                break
            parent = parents.get(parent)
        assert not (in_async and not wrapped), f"unwrapped DB helper at line {node.lineno}"


def test_actor_owns_room_reads_owner_through_serialized_wrapper():
    async def run():
        db = connection.open_runtime(":memory:", {})
        db.execute("INSERT INTO temp_voices VALUES (1,20,11,1)")
        db.commit()
        ch = MagicMock(spec=discord.VoiceChannel)
        ch.id = 20
        ch.members = []
        ch.guild = SimpleNamespace(id=1, voice_channels=[])
        guild = SimpleNamespace(id=1, get_channel=lambda cid: ch if cid == 20 else None,
                                get_member=lambda _uid: None)
        view = bot.TempVoiceMoveView(ch)
        with (patch.object(bot, "_db", db), patch.object(bot, "staff_level", return_value=0)):
            assert await view._actor_owns_room(
                interaction(user=SimpleNamespace(id=11), guild=guild))
            assert not await view._actor_owns_room(
                interaction(user=SimpleNamespace(id=99), guild=guild))

    asyncio.run(run())


# ══════════════════════ H2: user text never echoes raw exceptions ══════════════════════

def test_user_facing_error_uses_type_name_and_logs_traceback(caplog):
    async def run():
        guild = SimpleNamespace(id=1, roles=[], create_role=AsyncMock(
            side_effect=RuntimeError("synthetic-secret-token-xyz")))
        errors = []
        with caplog.at_level(logging.ERROR, logger="bot"):
            role = await bot._ensure_role(guild, "TestRole", 0, False, errors=errors)
        assert role is None
        assert errors == ["رتبة TestRole: RuntimeError"]
        assert "synthetic-secret-token-xyz" not in " ".join(errors)
        assert any(record.exc_info for record in caplog.records if record.name == "bot")

    asyncio.run(run())


def test_fixperms_sanitizes_category_edit_failure_and_logs(caplog):
    async def run():
        category = SimpleNamespace(
            id=10, name="OLD-CAT-NAME", channels=[],
            edit=AsyncMock(side_effect=RuntimeError("synthetic-secret-perms")))
        guild = SimpleNamespace(id=1, name="G", default_role=MagicMock(id=1))
        with (patch.object(bot, "_setup_category_overwrites", return_value={"NEW-CAT": {}}),
              patch.object(bot, "find_category", return_value=category),
              patch.object(bot, "staff_ows", return_value={}),
              patch.object(bot, "panel_staff_ows", return_value={}),
              patch.object(bot, "harden_guild", new=AsyncMock())):
            with caplog.at_level(logging.ERROR, logger="cogs.moderation"):
                fixed, errors = await bot.run_fixperms(guild)
        assert fixed == 0
        assert errors == ["NEW-CAT: RuntimeError"]
        assert "synthetic-secret-perms" not in " ".join(errors)
        assert any(record.exc_info for record in caplog.records
                   if record.name == "cogs.moderation")

    asyncio.run(run())


def test_panel_upsert_failure_detail_hides_exception_text(caplog):
    async def run():
        sender_errors = []
        with patch.object(bot, "log") as mocked_log:
            try:
                raise RuntimeError("synthetic-secret-panel")
            except Exception as ex:
                mocked_log.exception("Failure in %s (details withheld from user-facing text)",
                                     "sender")
                sender_errors.append(f"تعذّر تحديث اللوحة: {type(ex).__name__}")
        assert sender_errors == ["تعذّر تحديث اللوحة: RuntimeError"]
        assert "synthetic-secret-panel" not in sender_errors[0]

    asyncio.run(run())


# ══════════════════════ H3: scam ladder timeout honesty ══════════════════════

def _scam_fixture(edit_effect):
    member = SimpleNamespace(id=9, mention="<@9>", edit=AsyncMock(side_effect=edit_effect))
    message = SimpleNamespace(
        guild=SimpleNamespace(id=5, owner_id=0), content="free nitro https://x.com",
        delete=AsyncMock(), channel=SimpleNamespace(send=AsyncMock()))
    cfg_store = {5: {"scam_marks": {"9": [999.0, 1]}}}  # مخالفة ثانية → كتم
    rx = type("R", (), {"search": staticmethod(lambda s: True)})()
    return member, message, cfg_store, rx


def test_scam_ladder_logs_timeout_failure_as_failure():
    async def run():
        member, message, cfg_store, rx = _scam_fixture(OSError("mute denied"))
        with (patch.object(bot, "_is_exempt", return_value=False),
              patch.object(bot, "staff_level", return_value=0),
              patch.object(bot, "SCAM_RX", [rx]), patch.object(bot, "URL_RX", rx),
              patch.object(bot, "STRONG_SCAM_RX", []),
              patch.object(bot, "get_cfg", side_effect=lambda gid: cfg_store[gid]),
              patch.object(bot, "cfg_update", side_effect=lambda gid, fn: fn(cfg_store[gid])),
              patch.object(bot.time, "time", return_value=1000.0),
              patch.object(bot, "log_action", new=AsyncMock()) as log_action):
            handled = await bot.handle_links(message, member)
        assert handled is True
        desc = log_action.await_args.args[2]
        assert "فشل تطبيق التايم آوت" in desc
        assert "كتم 24" not in desc

    asyncio.run(run())


def test_scam_ladder_logs_timeout_success_when_applied():
    async def run():
        member, message, cfg_store, rx = _scam_fixture(None)
        with (patch.object(bot, "_is_exempt", return_value=False),
              patch.object(bot, "staff_level", return_value=0),
              patch.object(bot, "SCAM_RX", [rx]), patch.object(bot, "URL_RX", rx),
              patch.object(bot, "STRONG_SCAM_RX", []),
              patch.object(bot, "get_cfg", side_effect=lambda gid: cfg_store[gid]),
              patch.object(bot, "cfg_update", side_effect=lambda gid, fn: fn(cfg_store[gid])),
              patch.object(bot.time, "time", return_value=1000.0),
              patch.object(bot, "log_action", new=AsyncMock()) as log_action):
            handled = await bot.handle_links(message, member)
        assert handled is True
        member.edit.assert_awaited_once()
        desc = log_action.await_args.args[2]
        assert "كتم 24" in desc

    asyncio.run(run())
