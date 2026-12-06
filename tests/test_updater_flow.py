"""Offline GitHub-update tests with fake HTTP and synthetic files."""
import atexit
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

_TEST_DIR = tempfile.TemporaryDirectory(prefix="cb-updater-flow-")
atexit.register(_TEST_DIR.cleanup)
os.environ["DB_FILE"] = os.path.join(_TEST_DIR.name, "test.db")

import discord

import bot


class FakeResponse:
    def __init__(self, payload=None, data=b""):
        self.status = 200
        self.headers = {}
        self.payload = payload
        self.data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def json(self):
        return self.payload

    async def read(self):
        return self.data


class UpdateFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetched_requirements_are_snapshotted_and_owner_notified(self):
        with tempfile.TemporaryDirectory(prefix="cb-updater-files-") as temp:
            base = Path(temp)
            for name in ("main.py", "bot.py", "features.py", "config.py"):
                (base / name).write_text("old", encoding="utf-8")
            (base / "requirements.txt").write_text("old dependencies", encoding="utf-8")
            new = b"Pillow==13.0.0\n"
            blob_hash = bot._git_blob_sha1(new)
            urls = []

            class FakeSession:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_args):
                    return False

                def get(self, url, **_kwargs):
                    urls.append(url)
                    if "/commits/" in url:
                        return FakeResponse({"sha": "newsha", "commit": {"message": "test"}})
                    if "/git/trees/" in url:
                        return FakeResponse({"tree": [{"type": "blob", "path": "requirements.txt",
                                                       "sha": blob_hash, "url": "blob-url"}]})
                    return FakeResponse(data=new)

            old_cwd = os.getcwd()
            os.chdir(base)
            try:
                with (patch.dict(os.environ, {"CB_UPDATER_WORKER": "1", "CB_UPDATER_BOOT_ID": "boot"}),
                      patch.object(bot.C, "DB_FILE", str(base / "synthetic.db")),
                      patch.object(bot.C, "AUTO_UPDATE_TOKEN", "test-token"),
                      patch.object(bot.C, "AUTO_UPDATE_TAG", "release-test"),
                      patch.object(bot, "_UPDATER_BASE_DIR", str(base)),
                      patch.object(bot, "_LAST_UPDATE_ETAG", None),
                      patch.object(bot.aiohttp, "ClientSession", return_value=FakeSession()),
                      patch.object(bot, "_notify_updater_requirements", new=AsyncMock()) as notify):
                    updated, _ = await bot._check_and_apply_github_update()
                self.assertTrue(updated)
                self.assertIn("/commits/release-test", urls[0])
                self.assertEqual((base / "requirements.txt").read_bytes(), new)
                self.assertEqual((base / ".last_commit_sha").read_text().strip(), "newsha")
                state = bot.update_recovery._load_json(str(base / bot.update_recovery._PENDING))
                self.assertEqual(state["phase"], "pending")
                self.assertEqual((Path(state["backup"]) / "requirements.txt").read_text(), "old dependencies")
                notify.assert_awaited_once()
            finally:
                os.chdir(old_cwd)

    async def test_owner_notification_has_no_mentions(self):
        owner = SimpleNamespace(send=AsyncMock())
        with (patch.object(bot.C, "OWNER_IDS", [123]),
              patch.object(bot.bot, "get_user", return_value=owner)):
            await bot._notify_updater_requirements()
        self.assertFalse(owner.send.await_args.kwargs["allowed_mentions"].users)

    async def test_owner_dm_failure_is_handled(self):
        response = MagicMock(status=403, reason="Forbidden")
        owner = SimpleNamespace(send=AsyncMock(side_effect=discord.Forbidden(response, "no permission")))
        with (patch.object(bot.C, "OWNER_IDS", [123]),
              patch.object(bot.bot, "get_user", return_value=owner)):
            await bot._notify_updater_requirements()
        owner.send.assert_awaited_once()

    async def test_rollback_alert_goes_to_server_log_and_owner(self):
        with tempfile.TemporaryDirectory(prefix="cb-rollback-alert-") as temp:
            alert_path = Path(temp) / bot.update_recovery._ALERT
            bot.update_recovery._write_json(str(alert_path), {"sha": "bad"})
            owner = SimpleNamespace(send=AsyncMock())
            channel = SimpleNamespace(send=AsyncMock())
            with (patch.object(bot.C, "OWNER_IDS", [123]),
                  patch.object(bot, "bot", SimpleNamespace(guilds=[object()], get_user=lambda _id: owner)),
                  patch.object(bot, "find_text_channel", return_value=channel),
                  patch.object(bot.update_recovery, "_BASE_DIR", temp)):
                await bot._notify_updater_rollback()
            channel.send.assert_awaited_once()
            owner.send.assert_awaited_once()
            self.assertFalse(alert_path.exists())
