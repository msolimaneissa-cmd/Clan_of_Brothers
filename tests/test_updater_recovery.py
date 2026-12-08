"""Offline update recovery tests; all files are synthetic and isolated."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main


class UpdateRecoveryTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            "CB_UPDATER_WORKER": "1", "CB_UPDATER_BOOT_ID": "original-boot",
            "CB_SINGLE_PROCESS": "0",
        })
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix="cb-recovery-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.db = self.base / "synthetic.db"
        self.cwd = os.getcwd()
        os.chdir(self.base)
        self.addCleanup(os.chdir, self.cwd)
        for name in main._CORE:
            target = self.base / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("previous " + name, encoding="utf-8")
        (self.base / "requirements.txt").write_text("old dependencies", encoding="utf-8")
        (self.base / ".last_commit_sha").write_text("oldsha\n", encoding="utf-8")

    def read_state(self):
        return json.loads((self.base / main._PENDING).read_text(encoding="utf-8"))

    def test_single_process_flag_skips_supervisor_and_clears_worker_marker(self):
        def run_worker_without_supervisor_marker():
            self.assertNotIn("CB_UPDATER_WORKER", os.environ)
            return 23

        with (patch.dict(os.environ, {"CB_SINGLE_PROCESS": "1", "CB_UPDATER_WORKER": "1"}),
              patch.object(main, "_load_json", return_value=None),
              patch.object(main, "_run_worker", side_effect=run_worker_without_supervisor_marker),
              patch.object(main.subprocess, "Popen", side_effect=AssertionError("spawned child")) as popen):
            self.assertEqual(main._run(), 23)
        popen.assert_not_called()

    def test_dotenv_single_process_flag_is_loaded_before_startup_choice(self):
        (self.base / ".env").write_text("CB_SINGLE_PROCESS=1\n", encoding="utf-8")

        def run_worker_without_supervisor_marker():
            self.assertNotIn("CB_UPDATER_WORKER", os.environ)
            return 17

        with patch.dict(os.environ):
            os.environ.pop("CB_SINGLE_PROCESS", None)
            os.environ.pop("CB_UPDATER_WORKER", None)
            with (patch.object(main, "_BASE_DIR", str(self.base)),
                  patch.object(main, "_load_json", return_value=None),
                  patch.object(main, "_run_worker", side_effect=run_worker_without_supervisor_marker),
                  patch.object(main.subprocess, "Popen", side_effect=AssertionError("spawned child")) as popen):
                self.assertEqual(main._run(), 17)
                self.assertEqual(os.environ.get("CB_SINGLE_PROCESS"), "1")
            popen.assert_not_called()

    def install_runtime_logging_fixture(self):
        for name in ("runtime_logging.py", "settings.py"):
            source = Path(main.__file__).resolve().with_name(name)
            (self.base / name).write_bytes(source.read_bytes())

    def test_successful_update_marks_heartbeat_and_keeps_snapshot(self):
        state = main.prepare_update(str(self.base), {"bot.py": b"new bot"}, str(self.db), "newsha")
        self.assertEqual((self.base / "bot.py").read_bytes(), b"new bot")
        self.assertEqual((self.base / ".last_commit_sha").read_text().strip(), "newsha")
        main.mark_ready(str(self.base))
        self.assertEqual(self.read_state()["phase"], "pending")
        with patch.dict(os.environ, {"CB_UPDATER_BOOT_ID": "new-boot"}):
            main.mark_ready(str(self.base))
        self.assertEqual(self.read_state()["phase"], "healthy")
        self.assertEqual(json.loads((self.base / main._HEARTBEAT).read_text())["sha"], "newsha")
        self.assertEqual((Path(state["backup"]) / "bot.py").read_text(), "previous bot.py")

    def test_two_crashes_restore_core_requirements_assets_and_old_sha(self):
        asset = self.base / "assets" / "old.txt"
        asset.parent.mkdir()
        asset.write_bytes(b"original")
        staged = {"bot.py": b"broken", "requirements.txt": b"new", "assets/old.txt": b"new",
                  "assets/new.txt": b"created"}
        main.prepare_update(str(self.base), staged, str(self.db), "badsha")
        self.assertFalse(main.record_failed_boot(str(self.base)))
        self.assertTrue(main.record_failed_boot(str(self.base)))
        self.assertEqual(self.read_state()["phase"], "rolled_back")
        self.assertEqual((self.base / "bot.py").read_text(), "previous bot.py")
        self.assertEqual((self.base / "requirements.txt").read_text(), "old dependencies")
        self.assertEqual(asset.read_bytes(), b"original")
        self.assertFalse((self.base / "assets" / "new.txt").exists())
        self.assertEqual((self.base / ".last_commit_sha").read_text().strip(), "oldsha")
        self.assertEqual(json.loads((self.base / main._ALERT).read_text())["sha"], "badsha")
        with self.assertRaises(RuntimeError):
            main.prepare_update(str(self.base), {"bot.py": b"broken"}, str(self.db), "badsha")

    def test_partial_install_failure_restores_before_returning(self):
        original_write = main._atomic_write

        def fail_requirements(path, data):
            if path == str(self.base / "requirements.txt") and data == b"new requirements":
                raise OSError("synthetic install failure")
            return original_write(path, data)

        with (patch.object(main, "_atomic_write", side_effect=fail_requirements),
              self.assertRaises(OSError)):
            main.prepare_update(str(self.base), {"bot.py": b"new bot", "requirements.txt": b"new requirements"}, str(self.db), "bad")
        self.assertEqual((self.base / "bot.py").read_text(), "previous bot.py")
        self.assertEqual((self.base / "requirements.txt").read_text(), "old dependencies")
        self.assertEqual(self.read_state()["phase"], "rolled_back")

    def test_partial_install_and_failed_rollback_stays_installing(self):
        original_write = main._atomic_write

        def fail_install_and_restore(path, data):
            if path == str(self.base / "requirements.txt") and data == b"new requirements":
                raise OSError("synthetic install failure")
            if path == str(self.base / "bot.py") and data == b"previous bot.py":
                raise OSError("synthetic restore failure")
            return original_write(path, data)

        with (patch.object(main, "_atomic_write", side_effect=fail_install_and_restore),
              self.assertRaises(main.RecoveryRequired)):
            main.prepare_update(str(self.base), {"bot.py": b"new bot", "requirements.txt": b"new requirements"}, str(self.db), "bad")
        self.assertEqual(self.read_state()["phase"], "installing")
        main.restore_update(str(self.base), self.read_state())
        self.assertEqual((self.base / "bot.py").read_text(), "previous bot.py")
        self.assertEqual(self.read_state()["phase"], "rolled_back")

    def test_corrupted_snapshot_fails_closed(self):
        state = main.prepare_update(str(self.base), {"bot.py": b"new bot"}, str(self.db), "bad")
        (Path(state["backup"]) / "bot.py").write_text("corrupted")
        with self.assertRaises(RuntimeError):
            main.restore_update(str(self.base), state)
        self.assertEqual(self.read_state()["phase"], "pending")
        self.assertEqual((self.base / "bot.py").read_bytes(), b"new bot")

    def test_database_and_symlink_targets_are_rejected(self):
        with self.assertRaises(ValueError):
            main.prepare_update(str(self.base), {"assets/db": b"oops"}, str(self.base / "assets" / "db"), "bad")
        (self.base / "assets").symlink_to(self.base, target_is_directory=True)
        with self.assertRaises(ValueError):
            main.prepare_update(str(self.base), {"assets/bot.py": b"oops"}, str(self.db), "bad")

    def test_rollback_refuses_to_overwrite_unrelated_changes(self):
        state = main.prepare_update(str(self.base), {"bot.py": b"new"}, str(self.db), "bad")
        (self.base / "bot.py").write_text("staff changes")
        with self.assertRaises(RuntimeError):
            main.restore_update(str(self.base), state)
        self.assertEqual((self.base / "bot.py").read_text(), "staff changes")
        self.assertEqual(self.read_state()["phase"], "pending")

    def test_supervisor_restores_entry_that_fails_during_import(self):
        original = Path(main.__file__).read_text()
        (self.base / "main.py").write_text(original, encoding="utf-8")
        (self.base / "supervisor.py").write_text(original, encoding="utf-8")
        (self.base / "bot.py").write_text(
            "import main\ndef start_bot():\n    main.mark_ready(main._BASE_DIR)\n", encoding="utf-8")
        self.install_runtime_logging_fixture()
        main.prepare_update(str(self.base), {"main.py": b"raise RuntimeError('broken entry')\n"}, str(self.db), "badmain")
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        env.pop("CB_UPDATER_WORKER", None)
        result = subprocess.run([sys.executable, str(self.base / "supervisor.py")], cwd=self.base,
                                env=env, capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count("RuntimeError: broken entry"), 2)
        self.assertEqual(self.read_state()["phase"], "rolled_back")
        self.assertIn("def _run()", (self.base / "main.py").read_text())

    def test_successful_boot_after_update_creates_heartbeat(self):
        original = Path(main.__file__).read_text()
        (self.base / "main.py").write_text(original, encoding="utf-8")
        (self.base / "bot.py").write_text("old bot", encoding="utf-8")
        self.install_runtime_logging_fixture()
        new = b"import main\ndef start_bot():\n    main.mark_ready(main._BASE_DIR)\n"
        main.prepare_update(str(self.base), {"bot.py": new}, str(self.db), "newsha")
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        env.pop("CB_UPDATER_WORKER", None)
        result = subprocess.run([sys.executable, str(self.base / "main.py")], cwd=self.base,
                                env=env, capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_state()["phase"], "healthy")
        self.assertEqual(json.loads((self.base / main._HEARTBEAT).read_text())["sha"], "newsha")

    def test_supervisor_rolls_back_after_two_real_worker_failures(self):
        (self.base / "main.py").write_text(Path(main.__file__).read_text(), encoding="utf-8")
        (self.base / "bot.py").write_text(
            "import main\ndef start_bot():\n    main.mark_ready(main._BASE_DIR)\n", encoding="utf-8")
        self.install_runtime_logging_fixture()
        main.prepare_update(str(self.base), {"bot.py": b"def start_bot():\n    raise RuntimeError('synthetic failure')\n"}, str(self.db), "badsha")
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        env.pop("CB_UPDATER_WORKER", None)
        completed = subprocess.run([sys.executable, str(self.base / "main.py")], cwd=self.base,
                                   env=env, capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.read_state()["phase"], "rolled_back")
        self.assertEqual(completed.stderr.count("RuntimeError: synthetic failure"), 2)
        self.assertTrue((self.base / main._HEARTBEAT).exists())


if __name__ == "__main__":
    unittest.main()
