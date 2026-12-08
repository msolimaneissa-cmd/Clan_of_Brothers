"""Environment parsing and startup safeguards; no database or Discord access."""
import logging
import os
from pathlib import Path

from dotenv import load_dotenv


class ConfigurationError(ValueError):
    """A named setting is invalid or required for safe startup."""


def load_environment(path=None):
    """Load project .env without overriding the process environment."""
    target = Path(path) if path is not None else Path(__file__).resolve().parent / '.env'
    try:
        load_dotenv(dotenv_path=target, override=False, encoding='utf-8')
    except (OSError, UnicodeError, ValueError):
        logging.getLogger(__name__).warning('Unable to load dotenv configuration')


def env_int(name, default=0, *, minimum=0, maximum=(1 << 63) - 1):
    raw = os.environ.get(name, '').strip()
    if not raw:
        return default
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 19:
        raise ConfigurationError(f'{name} must be a valid non-negative integer')
    value = int(raw)
    if not minimum <= value <= maximum:
        raise ConfigurationError(f'{name} is outside the allowed range')
    return value


def env_ids(name):
    raw = os.environ.get(name, '').strip()
    if not raw:
        return set()
    values = set()
    for item in raw.split(','):
        item = item.strip()
        if not item.isascii() or not item.isdecimal() or len(item) > 19:
            raise ConfigurationError(f'{name} must contain comma-separated positive integers')
        value = int(item)
        if not 0 < value < (1 << 63):
            raise ConfigurationError(f'{name} contains an ID outside the allowed range')
        values.add(value)
    return values


def env_hex_key(name, byte_length=32):
    """Read an optional fixed-length hexadecimal secret without echoing its value."""
    raw = os.environ.get(name, '').strip()
    if not raw:
        return None
    if (type(byte_length) is not int or byte_length < 1
            or len(raw) != byte_length * 2):
        raise ConfigurationError(f'{name} must be exactly {byte_length * 2} hexadecimal characters')
    try:
        key = bytes.fromhex(raw)
    except ValueError as exc:
        raise ConfigurationError(f'{name} must be hexadecimal') from exc
    if len(key) != byte_length:
        raise ConfigurationError(f'{name} must be exactly {byte_length * 2} hexadecimal characters')
    return key


def validate_startup(owner_ids, primary_guild_id, strict_guild_lock):
    if not owner_ids:
        raise ConfigurationError('OWNER_IDS is required before starting the bot')
    if strict_guild_lock and not primary_guild_id:
        raise ConfigurationError('PRIMARY_GUILD_ID is required when STRICT_GUILD_LOCK is enabled')
