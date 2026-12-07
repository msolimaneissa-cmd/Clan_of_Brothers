"""Best-effort cgroup memory metrics, with no dependencies or network access.

These numbers describe the cgroup mount exposed to the process, not necessarily
one Python process or the complete hosting account. Files and limits can change
between reads. A missing or unlimited limit is reported as unknown.
"""
from pathlib import Path

_MAX_REASONABLE_BYTES = 1024**4  # Linux v1 may use a huge sentinel for unlimited.


def _number(path):
    try:
        with path.open('rb') as stream:
            value = stream.read(65)
        if len(value) > 64 or not value.strip().isdigit():
            return None
        number = int(value.strip())
        return number if 0 <= number <= _MAX_REASONABLE_BYTES else None
    except (OSError, ValueError):
        return None


def cgroup_memory(root='/sys/fs/cgroup'):
    """Return (current bytes, finite limit bytes), allowing unknown values."""
    base = Path(root)
    v2_current = base / 'memory.current'
    if v2_current.exists():
        used = _number(v2_current)
        limit = _number(base / 'memory.max')
    else:
        used = _number(base / 'memory' / 'memory.usage_in_bytes')
        limit = _number(base / 'memory' / 'memory.limit_in_bytes')
    return used, limit if limit and limit > 0 else None
