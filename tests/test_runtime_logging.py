"""Tests for safe process-local rotating log setup using temporary files only."""
import logging
import os

import pytest

import runtime_logging


def _cleanup_added_handlers(root, original_handlers):
    for handler in tuple(root.handlers):
        if handler not in original_handlers:
            root.removeHandler(handler)
            handler.close()


def test_configure_logging_anchors_relative_path_to_explicit_root(tmp_path):
    root = logging.getLogger()
    original_handlers = tuple(root.handlers)
    original_level = root.level
    try:
        file_handler = runtime_logging.configure_logging(
            log_file="nested/bot.log", base_dir=tmp_path, max_bytes=2 * 1024 * 1024)
        expected = os.path.abspath(tmp_path / "nested" / "bot.log")
        assert file_handler is not None
        assert file_handler.baseFilename == expected
    finally:
        _cleanup_added_handlers(root, original_handlers)
        root.setLevel(original_level)


def test_configure_logging_rejects_final_symlink_and_keeps_console_fallback(tmp_path):
    real_file = tmp_path / "real.log"
    alias = tmp_path / "alias.log"
    real_file.write_text("safe", encoding="utf-8")
    try:
        alias.symlink_to(real_file)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable on this filesystem")

    root = logging.getLogger()
    original_handlers = tuple(root.handlers)
    original_level = root.level
    try:
        result = runtime_logging.configure_logging(
            log_file=str(alias), base_dir=tmp_path, max_bytes=2 * 1024 * 1024)
        assert result is None
        assert alias.is_symlink()
        assert real_file.read_text(encoding="utf-8") == "safe"
        assert any(getattr(handler, "_cb_console_log", False) for handler in root.handlers)
    finally:
        _cleanup_added_handlers(root, original_handlers)
        root.setLevel(original_level)


def test_configure_logging_is_bounded_and_repeatable_for_temp_path(tmp_path):
    path = tmp_path / "nested" / "bot.log"
    root = logging.getLogger()
    original_handlers = tuple(root.handlers)
    original_level = root.level
    try:
        handler = runtime_logging.configure_logging(
            log_file=str(path), base_dir=tmp_path, max_bytes=2 * 1024 * 1024)
        assert handler is not None
        handler.emit(logging.LogRecord(
            "test.runtime_logging", logging.INFO, __file__, 1, "local test", (), None))
        assert path.exists()
        handlers = tuple(root.handlers)
        again = runtime_logging.configure_logging(
            log_file=str(path), base_dir=tmp_path, max_bytes=2 * 1024 * 1024)
        assert again is handler
        assert tuple(root.handlers) == handlers
        assert handler.maxBytes == 2 * 1024 * 1024
        assert handler.backupCount == 2
    finally:
        _cleanup_added_handlers(root, original_handlers)
        root.setLevel(original_level)


def test_invalid_limits_are_rejected_before_creating_log_files(tmp_path):
    with pytest.raises(ValueError):
        runtime_logging.configure_logging(
            log_file=str(tmp_path / "never.log"), base_dir=tmp_path, max_bytes=1)
    assert not (tmp_path / "never.log").exists()
