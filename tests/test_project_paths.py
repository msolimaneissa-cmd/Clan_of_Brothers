"""Project-managed paths must not change with the process working directory."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]


class ProjectPathTests(unittest.TestCase):
    def test_default_runtime_paths_are_anchored_to_project_when_started_elsewhere(self):
        with tempfile.TemporaryDirectory(prefix="cb-outside-cwd-") as outside:
            env = os.environ.copy()
            env.pop("DB_FILE", None)
            env.pop("ASSETS_DIR", None)
            env["PYTHONPATH"] = str(PROJECT_DIR) + os.pathsep + env.get("PYTHONPATH", "")
            script = """
import json
import config
import main
print(json.dumps({
    'project': main._BASE_DIR,
    'database': config.DB_FILE,
    'assets': config.ASSETS_DIR,
}))
"""
            result = subprocess.run(
                [sys.executable, "-c", script], cwd=outside, env=env,
                text=True, capture_output=True, check=False,
            )
            bot_env = env.copy()
            bot_env["DB_FILE"] = str(Path(outside) / "isolated-bot.db")
            bot_script = "import json, bot; print(json.dumps({'has_updater_state': hasattr(bot, '_UPDATER_STATE_FILE'), 'has_recovery': hasattr(bot, 'update_recovery')}))"
            bot_result = subprocess.run(
                [sys.executable, "-c", bot_script], cwd=outside, env=bot_env,
                text=True, capture_output=True, check=False,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        paths = json.loads(result.stdout.strip())
        expected = {
            "database": str(PROJECT_DIR / "clan_brothers.db"),
            "assets": str(PROJECT_DIR / "assets"),
        }
        for key, value in expected.items():
            with self.subTest(path=key):
                self.assertEqual(paths[key], value)
        self.assertEqual(bot_result.returncode, 0, bot_result.stderr)
        bot_flags = json.loads(bot_result.stdout.strip().splitlines()[-1])
        self.assertFalse(bot_flags["has_updater_state"])
        self.assertFalse(bot_flags["has_recovery"])
