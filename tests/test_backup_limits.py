"""Configured backup policy has hard retention and directory-size caps."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


_ROOT = Path(__file__).resolve().parents[1]


def _isolated_config_env(tmp_path):
    env = {name: os.environ[name] for name in
           ("PATH", "HOME", "TMPDIR", "TEMP", "LANG", "LC_ALL") if name in os.environ}
    env["PYTHONPATH"] = str(_ROOT)
    env["DB_FILE"] = str(tmp_path / "synthetic.sqlite")
    # Empty process values take precedence over any local .env without exposing it.
    for name in ("BACKUP_KEEP", "BACKUP_TOTAL_MAX_BYTES", "BACKUP_MAX_BYTES",
                 "BACKUP_ENCRYPTION_KEY", "OWNER_IDS", "GUILD_ID", "PRIMARY_GUILD_ID"):
        env[name] = ""
    return env


@pytest.mark.parametrize(("name", "value"), [
    ("BACKUP_KEEP", "8"),
    ("BACKUP_TOTAL_MAX_BYTES", str(1024 * 1024 * 1024 + 1)),
    ("BACKUP_MAX_BYTES", str(512 * 1024 * 1024 + 1)),
])
def test_configuration_rejects_values_above_backup_policy(name, value, tmp_path):
    env = _isolated_config_env(tmp_path)
    env[name] = value
    result = subprocess.run(
        [sys.executable, "-c", "import config"],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert name in result.stderr


def test_configured_defaults_have_headroom_for_natural_growth(tmp_path):
    # إصلاح C5: الافتراضيات القديمة (2 نسخة × 8MiB في مجلد 20MiB) كانت توقف النسخ
    # بصمت بعد أي نمو طبيعي وتمنع الإقلاع عند تفعيل المigrations.
    env = _isolated_config_env(tmp_path)
    result = subprocess.run(
        [sys.executable, "-c",
         "import config; print(config.BACKUP_KEEP, config.BACKUP_MAX_BYTES, "
         "config.BACKUP_TOTAL_MAX_BYTES)"],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == (
        f"3 {256 * 1024 * 1024} {600 * 1024 * 1024}")
