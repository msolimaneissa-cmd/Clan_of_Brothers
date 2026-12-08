"""Bounded application logging for low-disk hosting targets."""
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

_MIN_LOG_BYTES = 2 * 1024 * 1024
_MAX_LOG_BYTES = 5 * 1024 * 1024
_DEFAULT_LOG_BYTES = _MIN_LOG_BYTES
_BACKUP_COUNT = 2


def configure_logging(*, log_file=None, max_bytes=None, base_dir=None, level=logging.INFO):
    """Install one rotating file handler and one console handler, idempotently.

    The file is capped at 2–5 MiB with exactly two rollover copies. If the
    hosting filesystem is read-only or full, startup continues with console
    logging rather than failing the bot import/startup path.
    """
    if max_bytes is None:
        raw = os.environ.get("LOG_MAX_BYTES", "").strip()
        try:
            max_bytes = int(raw) if raw else _DEFAULT_LOG_BYTES
        except ValueError as exc:
            raise ValueError("LOG_MAX_BYTES must be between 2 and 5 MiB") from exc
    if type(max_bytes) is not int or not _MIN_LOG_BYTES <= max_bytes <= _MAX_LOG_BYTES:
        raise ValueError("LOG_MAX_BYTES must be between 2 and 5 MiB")

    project = Path(base_dir or Path(__file__).resolve().parent).resolve()
    configured_path = log_file if log_file is not None else os.environ.get("LOG_FILE", "")
    target = Path(configured_path) if configured_path else project / ".runtime" / "bot.log"
    if not target.is_absolute():
        target = project / target
    # Normalize `..` without resolving a final symlink: the latter must be
    # rejected before RotatingFileHandler opens the path.
    target = Path(os.path.abspath(os.fspath(target)))
    root = logging.getLogger()
    root.setLevel(level)

    file_handler = next((handler for handler in root.handlers
                         if getattr(handler, "_cb_rotating_log", False)
                         and Path(handler.baseFilename) == target), None)
    if file_handler is None:
        try:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if target.is_symlink():
                raise OSError("LOG_FILE must not be a symlink")
            file_handler = RotatingFileHandler(
                target, maxBytes=max_bytes, backupCount=_BACKUP_COUNT,
                encoding="utf-8", delay=True,
            )
            file_handler._cb_rotating_log = True
            file_handler.setLevel(level)
            file_handler.setFormatter(_formatter())
            root.addHandler(file_handler)
        except OSError:
            root.warning("Rotating log file unavailable; continuing with console logging")

    console = next((handler for handler in root.handlers
                    if getattr(handler, "_cb_console_log", False)), None)
    if console is None:
        console = logging.StreamHandler()
        console._cb_console_log = True
        console.setLevel(level)
        console.setFormatter(_formatter())
        root.addHandler(console)
    return file_handler


def _formatter():
    return logging.Formatter(
        fmt="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
